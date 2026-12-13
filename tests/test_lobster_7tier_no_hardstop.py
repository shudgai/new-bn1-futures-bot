"""Symmetric unit tests for NO hard-stop, 7-tier progressive trailing TP, 3M structure break, and profit-lock reentry."""

import pandas as pd

from core.services.entry_firewall import (
    evaluate_profit_lock_reentry,
    is_full_body_breakout_bar,
)
from core.services.exits.lobster_three_layer_exit import (
    evaluate_lobster_tick_emergency_exit,
)


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def test_no_percentage_hard_stop_when_3m_structure_intact():
    # -5% unrealized loss (5x -> -25% ROE), but 3M KC midline still UP and 1M close above 3M midline -> HOLD (no hard stop!)
    df_1m = _df([{"open": 0.96, "close": 0.955, "kc_middle": 0.98, "kc_upper": 1.02, "kc_lower": 0.94, "is_closed": True}])
    df_3m = _df([{"kc_middle": 0.940}, {"kc_middle": 0.950}])
    pos_long = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "p1", "extra": {}}
    ev = evaluate_lobster_tick_emergency_exit(pos_long, df_1m, df_3m, 0.950)
    assert ev is None


def test_seven_tier_progressive_trailing_tp_symmetric():
    df_1m_above = _df([{"open": 1.01, "close": 1.015, "kc_middle": 1.010, "kc_upper": 1.03, "kc_lower": 0.99, "is_closed": True}])
    df_1m_below = _df([{"open": 1.02, "close": 1.015, "kc_middle": 1.018, "kc_upper": 1.03, "kc_lower": 0.99, "is_closed": True}])
    df_3m = _df([{"kc_middle": 1.000}, {"kc_middle": 1.005}])

    # Tier 1: 3% lock 1%
    pos_t1 = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "t1", "extra": {"_peak_roi_pos_key": "t1", "peak_net_roi_pct": 4.0}}
    ev1 = evaluate_lobster_tick_emergency_exit(pos_t1, df_1m_above, df_3m, 1.002)  # ~0.5% < 1.0%
    assert ev1 is not None and ev1["reason"] == "EMERGENCY_7TIER_1_LONG" and ev1["zh_label"] == "1階鎖利(3%保1%)平多"

    # Tier 6 (20%~40%): peak 30%, current ~20% (< 21.6% = 30%*0.72) -> HOLD if closed 1M still above midline, EXIT if below midline
    pos_t6 = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "t6", "extra": {"_peak_roi_pos_key": "t6", "peak_net_roi_pct": 30.0}}
    assert evaluate_lobster_tick_emergency_exit(pos_t6, df_1m_above, df_3m, 1.041) is None
    ev6 = evaluate_lobster_tick_emergency_exit(pos_t6, df_1m_below, df_3m, 1.041)
    assert ev6 is not None and ev6["reason"] == "EMERGENCY_7TIER_6_TRAIL_LONG" and ev6["zh_label"] == "6階破軌回吐28%平多"

    # Tier 7 (40%+): SHORT symmetric flash crash (> 30% drawback -> < 70% of 50% = 35%)
    pos_t7 = {"side": "SHORT", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "t7", "extra": {"_peak_roi_pos_key": "t7", "peak_net_roi_pct": 50.0}}
    ev7 = evaluate_lobster_tick_emergency_exit(pos_t7, df_1m_above, df_3m, 0.935)  # ~32% < 35%
    assert ev7 is not None and ev7["reason"] == "EMERGENCY_7TIER_7_FLASH_SHORT" and ev7["zh_label"] == "7階閃崩硬底線平空"


def test_pure_3m_structure_break_symmetric():
    # Exit B2: 1M closed close breaks 1M KC midline ±0.08% buffer + MA1/MA3 dead/golden cross
    df_1m_dn = _df([
        {"open": 1.005, "close": 1.002, "kc_middle": 1.000, "kc_upper": 1.020, "kc_lower": 0.980, "is_closed": True},
        {"open": 1.002, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.020, "kc_lower": 0.980, "is_closed": True},
        {"open": 1.000, "close": 0.998, "kc_middle": 1.000, "kc_upper": 1.020, "kc_lower": 0.980, "is_closed": True},
    ])
    pos_l = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "b1", "extra": {}}
    ev_l = evaluate_lobster_tick_emergency_exit(pos_l, df_1m_dn, None, 0.998)
    assert ev_l is not None and ev_l["reason"] == "EMERGENCY_1M_MID_CROSS_LONG" and ev_l["zh_label"] == "破中軌死叉平多"

    df_1m_up = _df([
        {"open": 0.995, "close": 0.998, "kc_middle": 1.000, "kc_upper": 1.020, "kc_lower": 0.980, "is_closed": True},
        {"open": 0.998, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.020, "kc_lower": 0.980, "is_closed": True},
        {"open": 1.000, "close": 1.002, "kc_middle": 1.000, "kc_upper": 1.020, "kc_lower": 0.980, "is_closed": True},
    ])
    pos_s = {"side": "SHORT", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "b2", "extra": {}}
    ev_s = evaluate_lobster_tick_emergency_exit(pos_s, df_1m_up, None, 1.002)
    assert ev_s is not None and ev_s["reason"] == "EMERGENCY_1M_MID_CROSS_SHORT" and ev_s["zh_label"] == "破中軌金叉平空"


def test_profit_lock_reentry_and_full_body_breakout():
    df_1m = _df([
        {"open": 1.000, "high": 1.003, "low": 0.999, "close": 1.002, "kc_middle": 0.998, "kc_upper": 1.010, "kc_lower": 0.986, "is_closed": True},
        {"open": 1.002, "high": 1.006, "low": 1.001, "close": 1.005, "kc_middle": 1.000, "kc_upper": 1.012, "kc_lower": 0.988, "is_closed": True},
        {"open": 1.005, "high": 1.010, "low": 1.004, "close": 1.009, "kc_middle": 1.002, "kc_upper": 1.014, "kc_lower": 0.990, "is_closed": True},
        {"open": 1.009, "high": 1.021, "low": 1.008, "close": 1.020, "kc_middle": 1.005, "kc_upper": 1.020, "kc_lower": 0.990, "is_closed": True},
    ])
    df_5m = _df([{"ema7": 1.000}, {"ema7": 1.005}])

    # Full-body breakout bar exempts 1.8x room limit
    assert is_full_body_breakout_bar(df_1m.iloc[-1], "LONG") is True

    # Profit-lock reentry within TTL=3, wave count < 2, price within +0.5x round-trip fee
    ok, code, _, det = evaluate_profit_lock_reentry(
        "LONG", df_1m, df_5m, 1.019,
        last_exit_reason="PROFIT_LOCK_EXIT",
        last_exit_price=1.019,
        bars_since_last_exit=1,
        re_entry_count_in_wave=0,
    )
    assert ok is True and code == "PERMIT_PROFIT_LOCK_REENTRY_LONG" and det["exempt_1_8x_room"] is True

    # Wave limit 2 reached -> blocked
    ok_lim, code_lim, zh_lim, _ = evaluate_profit_lock_reentry(
        "LONG", df_1m, df_5m, 1.019,
        last_exit_reason="PROFIT_LOCK_EXIT",
        last_exit_price=1.019,
        bars_since_last_exit=1,
        re_entry_count_in_wave=2,
    )
    assert ok_lim is False and code_lim == "BLOCKED_REENTRY_WAVE_LIMIT" and zh_lim == "單波段延續接回已達2次上限"


def test_tick_1m_outer_band_collapse_symmetric():
    df_1m = _df([{"open": 1.00, "close": 1.00, "kc_middle": 1.00, "kc_upper": 1.02, "kc_lower": 0.98, "is_closed": True}])
    df_3m = _df([{"kc_middle": 0.97}, {"kc_middle": 0.98}])
    pos_l = {"side": "LONG", "entry_price": 1.00, "qty": 100.0, "leverage": 5.0, "position_uid": "c1", "extra": {}}
    ev_l = evaluate_lobster_tick_emergency_exit(pos_l, df_1m, df_3m, 0.979)
    assert ev_l is not None and ev_l["reason"] == "EMERGENCY_1M_OUTER_COLLAPSE_LONG" and ev_l["zh_label"] == "穿軌潰敗平多"

    pos_s = {"side": "SHORT", "entry_price": 1.00, "qty": 100.0, "leverage": 5.0, "position_uid": "c2", "extra": {}}
    ev_s = evaluate_lobster_tick_emergency_exit(pos_s, df_1m, df_3m, 1.021)
    assert ev_s is not None and ev_s["reason"] == "EMERGENCY_1M_OUTER_COLLAPSE_SHORT" and ev_s["zh_label"] == "穿軌潰敗平空"


def test_early_1m_doji_breakout_and_structure_break_flip():
    from core.services.entry_firewall import (
        evaluate_early_1m_breakout_entry,
        evaluate_structure_break_flip,
    )

    # Doji continuation on LONG (prev bar bullish, current bar open==close above 1M midline)
    df_doji = _df([
        {"open": 0.996, "high": 0.999, "low": 0.995, "close": 0.998, "kc_middle": 0.997, "kc_upper": 1.020, "kc_lower": 0.975, "is_closed": True},
        {"open": 0.998, "high": 1.002, "low": 0.997, "close": 1.001, "kc_middle": 0.998, "kc_upper": 1.021, "kc_lower": 0.976, "is_closed": True},
        {"open": 1.001, "high": 1.006, "low": 1.000, "close": 1.005, "kc_middle": 1.000, "kc_upper": 1.023, "kc_lower": 0.978, "is_closed": True},
        {"open": 1.006, "high": 1.007, "low": 1.005, "close": 1.006, "kc_middle": 1.002, "kc_upper": 1.025, "kc_lower": 0.980, "is_closed": True},
    ])
    ok_d, code_d, zh_d, det_d = evaluate_early_1m_breakout_entry("LONG", df_doji, 1.006)
    assert ok_d is True and code_d == "PERMIT_EARLY_1M_LONG" and zh_d == "十字星延續確認" and det_d["doji_confirmed"] is True

    # Structure break flip with 1.5x room & whipsaw 4-bar cooldown
    ok_f, code_f, zh_f, det_f = evaluate_structure_break_flip("LONG", df_doji, 1.006)
    assert ok_f is True and code_f == "PERMIT_STRUCTURE_BREAK_FLIP_LONG" and zh_f == "破軌反手開多" and det_f["count_in_15m_limit"] is False

    ok_w, code_w, zh_w, _ = evaluate_structure_break_flip("LONG", df_doji, 1.006, whipsaw_cooldown_bars=4)
    assert ok_w is False and code_w == "BLOCKED_WHIPSAW_COOLDOWN_4BARS" and zh_w == "震盪雙巴冷卻4根"


def test_meme_coin_kc_expansion_permits_outer_chase_and_contraction_blocks():
    from core.services.entry_firewall import evaluate_early_1m_breakout_entry

    # Expanding 1M KC channel (width 0.020 -> 0.026) + MA1<MA3 both down -> PERMIT even below kc_lower!
    df_exp_short = _df([
        {"open": 1.010, "high": 1.011, "low": 1.007, "close": 1.008, "kc_middle": 1.012, "kc_upper": 1.022, "kc_lower": 1.002, "is_closed": True},
        {"open": 1.008, "high": 1.009, "low": 1.004, "close": 1.005, "kc_middle": 1.010, "kc_upper": 1.020, "kc_lower": 1.000, "is_closed": True},
        {"open": 1.005, "high": 1.006, "low": 0.999, "close": 1.000, "kc_middle": 1.008, "kc_upper": 1.018, "kc_lower": 0.998, "is_closed": True},
        {"open": 1.000, "high": 1.001, "low": 0.990, "close": 0.991, "kc_middle": 1.005, "kc_upper": 1.018, "kc_lower": 0.992, "is_closed": True},
    ])
    ok_e, code_e, zh_e, _ = evaluate_early_1m_breakout_entry("SHORT", df_exp_short, 0.991)
    assert ok_e is True and code_e == "PERMIT_MEME_EXPANSION_SHORT" and zh_e == "妖幣開口破軌追空"

    # Contracting 1M KC channel (width 0.020 -> 0.016) + price > 0.8*width below lower -> BLOCKED
    df_con_short = df_exp_short.copy()
    df_con_short.loc[3, "kc_upper"] = 1.013
    df_con_short.loc[3, "kc_lower"] = 0.997  # width = 0.016 < 0.020
    ok_c, code_c, zh_c, _ = evaluate_early_1m_breakout_entry("SHORT", df_con_short, 0.980)
    assert ok_c is False and code_c == "BLOCKED_CONTRACTING_EXTREME_SHORT" and zh_c == "縮口極端乖離防追空"
