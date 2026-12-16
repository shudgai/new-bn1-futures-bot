"""10-scenario symmetric tests (A-J) for 3-layer exit priority (Waterfall + -8% Hard SL -> 3%+ Lock -> 3M EMA3 Moat) + 1.8 ATR chase guard."""

import pandas as pd
import pytest

from core.services.entry_firewall import (
    _EMERGENCY_SL_COOLDOWN,
    check_emergency_sl_cooldown,
    check_fakeout_spike_and_kc_outer_guard,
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

    # 場景 I: 追單攔截 (距 1M 中軌超過 2.5 * 1M_ATR)
    ok_i, code_i, _, _ = check_overextended_from_mid(side, 1.000 + 0.0026 * s, 1.000, 0.001)
    assert ok_i is False and code_i == f"BLOCKED_OVEREXTENDED_FROM_MID_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_scenarios_1_to_5_fakeout_spike_kc_outer_and_hard_sl_status(side):
    """場景 1~5: 08:50 假突破誘多/誘空、貼近 KC 外軌 80% 攔截、理想回踩放行、-8.0% 硬止損狀態顯示與觸發。"""
    s = 1.0 if side == "LONG" else -1.0

    # 場景 1 & 2: 前一根 1.5*1M_ATR 暴衝 + 當前收反色 K 棒 -> BLOCKED_FAKEOUT_SPIKE_PULLBACK_*
    df_fakeout = _df([
        {"open": 1.000, "close": 1.000 + 0.0015 * s, "kc_middle": 1.000, "kc_upper": 1.010, "atr": 0.001, "is_closed": True},
        {"open": 1.000 + 0.0015 * s, "close": 1.000 + 0.0012 * s, "kc_middle": 1.000, "kc_upper": 1.010, "atr": 0.001, "is_closed": True},
    ])
    ok1, c1, _, _ = check_fakeout_spike_and_kc_outer_guard(side, df_fakeout, 1.000 + 0.0012 * s)
    assert ok1 is False and c1 == f"BLOCKED_FAKEOUT_SPIKE_PULLBACK_{side}"

    # 場景 5: 衝出 KC 外軌 (>= 1.05 * kc_half_width) -> BLOCK_CHASE_KC_EDGE
    df_near_band = _df([
        {"open": 1.000, "close": 1.000 + 0.0005 * s, "kc_middle": 1.000, "kc_upper": 1.010, "atr": 0.001, "is_closed": True},
        {"open": 1.000 + 0.0005 * s, "close": 1.000 + 0.0106 * s, "kc_middle": 1.000, "kc_upper": 1.010, "atr": 0.001, "is_closed": True},
    ])
    ok3, c3, _, _ = check_fakeout_spike_and_kc_outer_guard(side, df_near_band, 1.000 + 0.0106 * s)
    assert ok3 is False and c3 == "BLOCK_CHASE_KC_EDGE"

    # 場景 4: 理想回踩確認進場 (距中軌 0.3 * kc_half_width、順向收線、前無暴衝反轉) -> PERMIT
    df_ideal = _df([
        {"open": 1.000, "close": 1.000 + 0.0005 * s, "kc_middle": 1.000, "kc_upper": 1.010, "atr": 0.001, "is_closed": True},
        {"open": 1.000 + 0.0005 * s, "close": 1.000 + 0.0030 * s, "kc_middle": 1.000, "kc_upper": 1.010, "atr": 0.001, "is_closed": True},
    ])
    ok4, _, _, _ = check_fakeout_spike_and_kc_outer_guard(side, df_ideal, 1.000 + 0.0030 * s)
    assert ok4 is True

    # 場景 5: -8.0% 硬止損狀態顯示與 ROE = -8.1% 立即平倉
    pos_sl = {"side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"sl5_{side}", "extra": {}}
    df_hold = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000, "kc_middle": 1.000, "atr": 0.005, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 1.000, "close": 1.000, "kc_middle": 1.000, "atr": 0.005, "is_closed": False},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_sl, df_hold, None, 1.000 + 0.001 * s) is None
    lock_st = pos_sl["extra"]["net_roi_profit_lock_state"]
    assert lock_st["hard_stop_roe_pct"] == -8.0 and "硬止損 -8.0%" in lock_st["rule"]

    df_slow_sl = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000 - 0.015 * s, "close": 1.000 - 0.015 * s, "kc_middle": 1.000, "atr": 0.005, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 1.000 - 0.015 * s, "close": 1.000 - 0.017 * s, "kc_middle": 1.000, "atr": 0.005, "is_closed": False},
    ])
    ev_sl = evaluate_lobster_tick_emergency_exit(pos_sl, df_slow_sl, None, 1.000 - 0.017 * s)
    assert ev_sl is not None and ev_sl["reason"] == "EXIT_HARD_SL_ROE_8PCT" and ev_sl["reduceOnly"] is True


def test_dual_ema_entry_resonance_long_and_short():
    """場景 1~4：5M EMA10 雙模式放行（模式 A 順向貼線 / 模式 B 強勢脫離）+ 2.2 ATR 魚尾攔截（多空對稱）。"""
    from core.services.entry_firewall import check_dual_ema_resonance

    # 場景 2（模式 A 開多）：5M EMA10 向上、3M EMA3 向上、現價在 ema10 + 0.15*ATR
    df3_bull = pd.DataFrame({"close": [0.00980, 0.00990], "ema3": [0.00985, 0.00992]})
    df5_bull = pd.DataFrame({"close": [0.00975, 0.00985], "ema10": [0.00980, 0.00985]})
    ok_a, code_a, _, _ = check_dual_ema_resonance("LONG", 0.00996, df3_bull, df5_bull, 0.00010)
    assert ok_a is True and code_a == ""

    # 場景 3（模式 B 強勢脫離首波開多）：5M EMA10 仍微幅向下，但現價衝上 ema10 + 0.40*ATR 且 3M EMA3 > 5M EMA10
    df5_slight_dn = pd.DataFrame({"close": [0.00995, 0.00985], "ema10": [0.00992, 0.00985]})
    df3_break = pd.DataFrame({"close": [0.00984, 0.00988], "ema3": [0.00984, 0.00987]})
    ok_b, code_b, _, _ = check_dual_ema_resonance("LONG", 0.009895, df3_break, df5_slight_dn, 0.00010)
    assert ok_b is True and code_b == ""

    # 場景 1（復現 08:53~09:01 慢線托底陷阱）：5M EMA10 向上墊高、現價貼線未破 0.35*ATR -> 阻擋開空
    df3_bear = pd.DataFrame({"close": [0.00990, 0.00986], "ema3": [0.00989, 0.00986]})
    ok_trap, code_trap, _, _ = check_dual_ema_resonance("SHORT", 0.00983, df3_bear, df5_bull, 0.00010)
    assert ok_trap is False and code_trap == "BLOCKED_SLOW_EMA10_SUPPORT_OR_MISMATCH_SHORT"

    # 場景 4（極端魚尾過度發散 > 6.0*ATR 攔截）
    df3_fish = pd.DataFrame({"close": [0.01045, 0.01050], "ema3": [0.01046, 0.01050]})
    ok_fish, code_fish, _, _ = check_dual_ema_resonance("LONG", 0.01052, df3_fish, df5_bull, 0.00010)
    assert ok_fish is False and code_fish == "BLOCKED_SLOW_EMA10_RESISTANCE_OR_MISMATCH_LONG"

    # 空單模式 A 正常放行
    df3_bear2 = pd.DataFrame({"close": [0.01020, 0.01010], "ema3": [0.01015, 0.01008]})
    df5_bear2 = pd.DataFrame({"close": [0.01025, 0.01015], "ema10": [0.01020, 0.01015]})
    ok_s, code_s, _, _ = check_dual_ema_resonance("SHORT", 0.01004, df3_bear2, df5_bear2, 0.00010)
    assert ok_s is True and code_s == ""


def test_layer3_dual_ema_stage_a_moat_and_stage_b_profit_turn():
    """場景 6~8：第三層雙線分階段動態護城河（低浮盈<5%守 5M EMA10，曾達>=5%切換 3M EMA3 抓轉折＋5M EMA10 兜底）。"""
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit
    df1 = pd.DataFrame({
        "open": [0.01000, 0.00998, 0.00996],
        "high": [0.01002, 0.01000, 0.00998],
        "low": [0.00996, 0.00994, 0.00992],
        "close": [0.00998, 0.00996, 0.00995],
        "atr": [0.00010, 0.00010, 0.00010],
        "is_closed": [True, True, True],
    })
    df3_turn_up = pd.DataFrame({"close": [0.00990, 0.00992], "ema3": [0.00988, 0.00991], "is_closed": [True, True]})
    df5_down = pd.DataFrame({"close": [0.01010, 0.01005], "ema10": [0.01008, 0.01005], "is_closed": [True, True]})

    # 場景 6（階段 A 空單，peak_roe < 5%）：5M EMA10 向下且收盤 < 5M EMA10 - 0.25*ATR -> 續抱防洗
    pos_s_a = {"side": "SHORT", "entry_price": 0.01000, "leverage": 5.0, "extra": {"peak_net_roi_pct": 2.0}}
    reason_a, _, _ = evaluate_lobster_three_layer_exit(df1, pos_s_a, 0.00995, frame_3m=df3_turn_up, frame_5m=df5_down)
    assert reason_a is None
    assert pos_s_a["extra"].get("htf_hold_status") == "HOLD_5M_EMA10_DEEP_MOAT_INTACT"

    # 場景 7（階段 B 空單，已關閉作法 B 簡化開關）：peak_roe >= 5% 且 3M EMA3 勾頭穿破 -> EXIT_PROFIT_3M_EMA3_TURN_SHORT
    pos_s_b = {"side": "SHORT", "entry_price": 0.01010, "leverage": 5.0, "extra": {"peak_net_roi_pct": 7.5}}
    reason_b, _, _ = evaluate_lobster_three_layer_exit(df1, pos_s_b, 0.00995, frame_3m=df3_turn_up, frame_5m=df5_down)
    assert reason_b == "EXIT_PROFIT_3M_EMA3_TURN_SHORT"

    # 場景 8（階段 B 多單貫穿 5M EMA10 兜底逃命）
    df1_l = pd.DataFrame({
        "open": [0.01000, 0.00999, 0.00998],
        "high": [0.01002, 0.01001, 0.00999],
        "low": [0.00998, 0.00997, 0.00991],
        "close": [0.00999, 0.00998, 0.00992],
        "atr": [0.00010, 0.00010, 0.00010],
        "is_closed": [True, True, True],
    })
    df3_still_up = pd.DataFrame({"close": [0.01005, 0.01008], "ema3": [0.01005, 0.01007], "is_closed": [True, True]})
    df5_rev_dn = pd.DataFrame({"close": [0.00998, 0.00994], "ema10": [0.00998, 0.00994], "is_closed": [True, True]})
    pos_l_b = {"side": "LONG", "entry_price": 0.00980, "leverage": 5.0, "extra": {"peak_net_roi_pct": 7.5}}
    reason_lb, _, _ = evaluate_lobster_three_layer_exit(df1_l, pos_l_b, 0.00992, frame_3m=df3_still_up, frame_5m=df5_rev_dn)
    assert reason_lb == "EXIT_PROFIT_3M_EMA3_TURN_LONG"


def test_scenarios_6_9_16_17_18_wick_persistence_ratchet_and_dust(tmp_path):
    """場景 6, 9, 16, 17, 18：避雷針長影線、狀態機持久化、平滑只升不降階梯鎖利、碎倉對帳、4.5%以下抗洗盤。"""
    from core.services.exits.lobster_three_layer_exit import (
        compute_step_lock_tier_and_floor,
        load_exit_state_machine,
        reconcile_exit_state_with_exchange_position,
        save_exit_state_machine,
    )

    # 場景 6：避雷針長上影線 (>= 1.2*ATR) 未突破高點 -> 阻擋開多；長下影線完全對稱
    df_upper_wick = _df([
        {"open": 1.0000, "high": 1.0020, "low": 0.9998, "close": 1.0005, "kc_middle": 1.0000, "kc_upper": 1.0100, "atr": 0.0010, "is_closed": True},
        {"open": 1.0005, "high": 1.0010, "low": 1.0000, "close": 1.0008, "kc_middle": 1.0000, "kc_upper": 1.0100, "atr": 0.0010, "is_closed": True},
    ])
    ok_uw, code_uw, _, _ = check_fakeout_spike_and_kc_outer_guard("LONG", df_upper_wick, 1.0008)
    assert ok_uw is False and code_uw == "BLOCKED_UPPER_WICK_REJECTION_LONG"

    df_lower_wick = _df([
        {"open": 1.0000, "high": 1.0002, "low": 0.9980, "close": 0.9995, "kc_middle": 1.0000, "kc_upper": 1.0100, "atr": 0.0010, "is_closed": True},
        {"open": 0.9995, "high": 1.0000, "low": 0.9990, "close": 0.9992, "kc_middle": 1.0000, "kc_upper": 1.0100, "atr": 0.0010, "is_closed": True},
    ])
    ok_lw, code_lw, _, _ = check_fakeout_spike_and_kc_outer_guard("SHORT", df_lower_wick, 0.9992)
    assert ok_lw is False and code_lw == "BLOCKED_LOWER_WICK_REJECTION_SHORT"

    # 場景 16：5x 槓桿平滑遞進階梯全檔位 (5%鎖1%, 6%鎖2%, 7%鎖3%, 8%鎖4%起)
    expected = [
        (5.5, 1.0),
        (6.5, 2.0),
        (7.5, 3.0),
        (8.0, 4.0),
        (11.9, 7.9),
        (12.0, 7.8),  # raw 7.8, monotonic ratchet keeps >= prev
        (18.0, 12.96),
        (25.0, 20.0),
        (35.0, 29.75),
    ]
    for peak, exp_floor in expected:
        _, _, fl = compute_step_lock_tier_and_floor(peak)
        assert abs(fl - exp_floor) < 1e-6

    # 場景 18：5.0% 以下不啟動硬鎖利
    assert compute_step_lock_tier_and_floor(4.8) == (0, 0.0, 0.0)

    # 場景 9 & 17：狀態機持久化保留 + 零倉位 / <1.0 USDT 碎倉對帳歸零
    sm_file = str(tmp_path / "state_machine_龙虾_USDT.json")
    save_exit_state_machine(
        "龙虾/USDT",
        {"peak_roe": 7.5, "stage_b_locked": True, "highest_lock_floor_roe": 3.9, "exit_in_flight": False},
        path=sm_file,
    )
    loaded = load_exit_state_machine("龙虾/USDT", path=sm_file)
    assert loaded["peak_roe"] == 7.5 and loaded["stage_b_locked"] is True and loaded["highest_lock_floor_roe"] == 3.9

    # 碎倉 (< 1.0 USDT) 自動清空
    cleared = reconcile_exit_state_with_exchange_position("龙虾/USDT", position_amt=50.0, mark_price=0.009, state=loaded, path=sm_file)
    assert cleared["peak_roe"] == 0.0 and cleared["stage_b_locked"] is False and cleared["highest_lock_floor_roe"] == 0.0
    reloaded = load_exit_state_machine("龙虾/USDT", path=sm_file)
    assert reloaded["peak_roe"] == 0.0 and reloaded["stage_b_locked"] is False


def test_kc_end_60pct_3m_kc_direction_and_narrow_width_guards():
    """驗證三項進場防呆：60% 通道半寬防追末端、3M KC 方向防逆勢、0.6% 窄幅通道防震盪雙巴（多空對稱）。"""
    from core.services.entry_firewall import (
        check_fakeout_spike_and_kc_outer_guard,
        check_narrow_kc_width,
        final_entry_gate,
    )

    # 1. 窄幅箱體震盪過濾 (Upper - Lower) / Mid < 0.004 -> BLOCK_NARROW_KC_WIDTH
    ok_nw, code_nw, _, _ = check_narrow_kc_width(1.0015, 0.9985, 1.0000)  # width = 0.003 < 0.004
    assert ok_nw is False and code_nw == "BLOCK_NARROW_KC_WIDTH"
    ok_wide, _, _, _ = check_narrow_kc_width(1.0030, 0.9970, 1.0000)  # width = 0.006 >= 0.004
    assert ok_wide is True

    # 2. 禁止衝出 KC 通道外軌 (>= 105% 半寬)
    for side, s in (("LONG", 1.0), ("SHORT", -1.0)):
        df_kc = _df([
            {"open": 1.000, "close": 1.000 + 0.0005 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001, "is_closed": True},
            {"open": 1.000 + 0.0005 * s, "close": 1.000 + 0.0106 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001, "is_closed": True},
        ])
        ok_105, c_105, _, _ = check_fakeout_spike_and_kc_outer_guard(side, df_kc, 1.000 + 0.0106 * s)
        assert ok_105 is False and c_105 == "BLOCK_CHASE_KC_EDGE"

    # 3. 3M KC 中軌方向過濾（多空對稱）
    df1_l = _df([
        {"open": 1.000, "high": 1.002, "low": 0.999, "close": 1.001, "kc_middle": 0.999, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.002, "is_closed": True},
        {"open": 1.001, "high": 1.003, "low": 1.000, "close": 1.002, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.002, "is_closed": True},
    ])
    df3_down = pd.DataFrame({"close": [1.005, 1.001], "kc_middle": [1.004, 1.002], "ema3": [1.000, 1.001]})
    ok_l3, c_l3, _, _ = final_entry_gate("LONG", df1_l, 1.002, closed_3m=df3_down)
    assert ok_l3 is False and c_l3 == "BLOCK_LONG_3M_KC_DOWN"

    df1_s = _df([
        {"open": 1.000, "high": 1.001, "low": 0.998, "close": 0.999, "kc_middle": 1.001, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.002, "is_closed": True},
        {"open": 0.999, "high": 1.000, "low": 0.997, "close": 0.998, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.002, "is_closed": True},
    ])
    df3_up = pd.DataFrame({"close": [0.995, 0.999], "kc_middle": [0.996, 0.998], "ema3": [1.000, 0.999]})
    ok_s3, c_s3, _, _ = final_entry_gate("SHORT", df1_s, 0.998, closed_3m=df3_up)
    assert ok_s3 is False and c_s3 == "BLOCK_SHORT_3M_KC_UP"


def test_short_anti_chasing_filter():
    from core.services.entry_firewall import check_short_anti_chasing

    def frame(lows):
        rows = []
        for i, low in enumerate(lows):
            close = low + 0.002
            rows.append({
                "open": close + 0.001,
                "high": close + 0.002,
                "low": low,
                "close": close,
            })
        return pd.DataFrame(rows)

    ind_1m = {
        "kc_mid_slope": -0.001,
        "kc_mid": 1.012,
        "kc_upper": 1.020,
        "kc_lower": 1.000,
    }
    ind_3m = {"kc_mid_slope": -0.001, "ema7": 1.010}
    ind_5m = {"ema10": 1.011}
    lows = [1.017 - i * 0.001 for i in range(15)]
    df = frame(lows)

    allowed, reason = check_short_anti_chasing(df, ind_1m, ind_3m, ind_5m)
    assert allowed is True
    assert reason == "PASS"

    allowed, reason = check_short_anti_chasing(
        df,
        ind_1m,
        {"kc_mid_slope": 0.0, "ema7": 1.010},
        ind_5m,
    )
    assert allowed is False
    assert reason == "BLOCK_3M_KC_NOT_DOWN"

    allowed, reason = check_short_anti_chasing(
        df,
        ind_1m,
        ind_3m,
        {"ema10": 1.000},
    )
    assert allowed is False
    assert reason == "BLOCK_ABOVE_EMA"

    higher_lows_frame = frame([1.000, 1.000, 1.000, 1.000, 1.000, 1.000,
                               1.000, 1.000, 1.000, 1.000, 1.000, 1.000,
                               0.995, 0.994, 0.993])
    allowed, reason = check_short_anti_chasing(
        higher_lows_frame,
        ind_1m,
        ind_3m,
        ind_5m,
    )
    assert allowed is False
    assert reason in {"BLOCK_HIGHER_LOWS", "BLOCK_OVERSOLD_KC"}


def test_3m_ema3_mid_distance_and_expansion_guard():
    """驗證 3M EMA3 距 3M KC 中軌最小乖離(>=25%半寬)與持續往外擴張確認（多空 100% 對稱）。"""
    from core.services.entry_firewall import check_3m_ema3_mid_expansion

    for side, s in (("LONG", 1.0), ("SHORT", -1.0)):
        # A. 離中軌過近 (< 15% 半寬) -> BLOCK_3M_EMA3_TOO_CLOSE_TO_MID
        df3_close = pd.DataFrame({
            "close": [1.000, 1.000 + 0.001 * s],
            "kc_middle": [1.000, 1.000],
            "kc_upper": [1.010, 1.010],
            "ema3": [1.000 + 0.0005 * s, 1.000 + 0.0012 * s],  # dist = 0.0012 = 12% < 15%
        })
        ok_c, code_c, _, _ = check_3m_ema3_mid_expansion(side, df3_close)
        assert ok_c is False and code_c == "BLOCK_3M_EMA3_TOO_CLOSE_TO_MID"

        # B. 距離足夠 (>= 25% 半寬) 但未往外擴張 (dist_now <= dist_prev) -> BLOCK_3M_EMA3_NOT_EXPANDING
        df3_shrink = pd.DataFrame({
            "close": [1.000 + 0.005 * s, 1.000 + 0.004 * s],
            "kc_middle": [1.000, 1.000],
            "kc_upper": [1.010, 1.010],
            "ema3": [1.000 + 0.005 * s, 1.000 + 0.004 * s],  # dist 0.005 -> 0.004 (收斂)
        })
        ok_s, code_s, _, _ = check_3m_ema3_mid_expansion(side, df3_shrink)
        assert ok_s is False and code_s == "BLOCK_3M_EMA3_NOT_EXPANDING"

        # C. 甜蜜區間：順勢側且距離 >= 25% 半寬並持續往外擴張 -> PASS
        df3_expand = pd.DataFrame({
            "close": [1.000 + 0.003 * s, 1.000 + 0.0045 * s],
            "kc_middle": [1.000, 1.000],
            "kc_upper": [1.010, 1.010],
            "ema3": [1.000 + 0.003 * s, 1.000 + 0.0045 * s],  # dist 0.003 -> 0.0045 (擴張)
        })
        ok_p, code_p, _, _ = check_3m_ema3_mid_expansion(side, df3_expand)
        assert ok_p is True and code_p == "OK"


def test_pullback_confirm_and_one_way_convergence_defense():
    """驗證急回測轉折確認（TTL）與持倉 3M EMA3 收斂單向防守（低浮盈提前平倉 / 高浮盈單向收緊鎖利）。"""
    from core.services.entry_firewall import check_pullback_confirm
    from core.services.exits.lobster_three_layer_exit import _evaluate_3m_ema3_convergence_defense

    # 1. 急跌回測中軌但尚未收綠轉折 -> BLOCK_WAIT_PULLBACK_CONFIRM
    df1_pb = _df([
        {"open": 1.005, "close": 1.002, "atr": 0.002, "is_closed": True},  # 急跌 >= 1.0 ATR
        {"open": 1.002, "close": 1.001, "atr": 0.002, "is_closed": True},
        {"open": 1.001, "close": 1.0005, "atr": 0.002, "is_closed": True},  # 仍收黑
    ])
    df3_mid = pd.DataFrame({"kc_middle": [0.999, 0.999]})
    ok_pb, code_pb, _, _ = check_pullback_confirm("LONG", df1_pb, df3_mid)
    assert ok_pb is False and code_pb == "BLOCK_WAIT_PULLBACK_CONFIRM"

    # 2. 持倉單向防守：低浮盈 (< 3.0%) + 收斂至 <= 15% 半寬 -> 提前平倉防守
    df3_conv = pd.DataFrame({
        "close": [1.003, 1.001],
        "kc_middle": [1.000, 1.000],
        "kc_upper": [1.010, 1.010],
        "ema3": [1.003, 1.001],  # dist 0.003 -> 0.001 (10% <= 15%)
        "is_closed": [True, True],
    })
    extra_low = {}
    ev_low = _evaluate_3m_ema3_convergence_defense("LONG", df3_conv, net_roi_pct=1.2, tier=0, extra=extra_low)
    assert ev_low is not None and ev_low["reason"] == "EXIT_3M_EMA3_CONVERGENCE_DEFENSE_LONG"

    # 3. 持倉單向防守：高浮盈 (>= 3.0%) + 收斂 -> 單向收緊 highest_lock_floor_roe，不調鬆
    extra_hi = {"highest_lock_floor_roe": 2.0, "current_lock_floor_roi": 2.0}
    ev_hi = _evaluate_3m_ema3_convergence_defense("LONG", df3_conv, net_roi_pct=5.0, tier=1, extra=extra_hi)
    assert ev_hi is None and extra_hi["highest_lock_floor_roe"] == 3.5 and extra_hi["convergence_tightened"] is True


def test_closed_candle_buffer_exit_and_expansion_3m_ema3_trail():
    """驗證收盤站穩均線緩衝確認防洗盤 ＋ 順勢乖離擴大單向推進 3M EMA3 移動停利線（多空對稱）。"""
    from core.services.exits.lobster_three_layer_exit import (
        evaluate_lobster_three_layer_exit,
        update_expansion_3m_ema3_trail,
    )

    # 1. 空單順勢下跌中，已收盤價僅微幅反彈至 5M EMA10 (0.01005) 未超過 +0.08% 緩衝 -> 續抱防洗
    df1_s = pd.DataFrame({
        "open": [0.01000, 0.01001, 0.01002],
        "high": [0.01002, 0.01003, 0.01009],  # 盤中插針上影線穿過 5M EMA10
        "low": [0.00998, 0.00999, 0.01001],
        "close": [0.01001, 0.01002, 0.01005],  # 收盤仍在緩衝內 (0.01005 < 0.01005 * 1.0008)
        "atr": [0.00010, 0.00010, 0.00010],
        "is_closed": [True, True, True],
    })
    df5_dn = pd.DataFrame({"close": [0.01010, 0.01005], "ema10": [0.01008, 0.01005], "is_closed": [True, True]})
    pos_s = {"side": "SHORT", "entry_price": 0.01006, "leverage": 5.0, "extra": {"peak_net_roi_pct": 1.0}}
    reason_s, _, _ = evaluate_lobster_three_layer_exit(df1_s, pos_s, 0.01005, frame_5m=df5_dn)
    assert reason_s is None and pos_s["extra"].get("htf_hold_status") == "HOLD_5M_EMA10_DEEP_MOAT_INTACT"

    # 2. 順勢乖離擴大：3M EMA3 移動停利線單向推進（多單只升不降、空單只降不升）
    ex_l = {}
    t1 = update_expansion_3m_ema3_trail("LONG", 1.010, ex_l)
    t2 = update_expansion_3m_ema3_trail("LONG", 1.020, ex_l)
    t3 = update_expansion_3m_ema3_trail("LONG", 1.015, ex_l)  # 回落不可調鬆
    assert t2 > t1 and t3 == t2

    ex_s = {}
    s1 = update_expansion_3m_ema3_trail("SHORT", 0.990, ex_s)
    s2 = update_expansion_3m_ema3_trail("SHORT", 0.980, ex_s)
    s3 = update_expansion_3m_ema3_trail("SHORT", 0.985, ex_s)  # 反彈不可調鬆
    assert s2 < s1 and s3 == s2
