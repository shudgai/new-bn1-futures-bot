"""Unit tests for 龙虾/USDT symmetric LONG/SHORT master entry firewall."""

import pandas as pd

from core.services.entry_firewall import (
    LOBSTER_FIREWALL_ZH_LABELS,
    evaluate_lobster_symmetric_firewall,
)


def _df_bars(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _make_bear_1m(closes: list[float], *, lower_wick: float = 0.0002) -> pd.DataFrame:
    rows = []
    for idx, c in enumerate(closes):
        o = closes[idx - 1] if idx > 0 else c + 0.002
        h = max(o, c) + 0.0003
        l = min(o, c) - lower_wick
        rows.append(
            {
                "open_time": 1_700_000_000_000 + idx * 60_000,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "kc_middle": c + 0.008 - idx * 0.0001,
                "kc_upper": c + 0.020,
                "kc_lower": c - 0.020,
                "atr": 0.004,
                "is_closed": True,
            }
        )
    return _df_bars(rows)


def _make_3m(mids: list[float]) -> pd.DataFrame:
    return _df_bars(
        [
            {"open_time": 1_700_000_000_000 + i * 180_000, "kc_middle": m, "close": m}
            for i, m in enumerate(mids)
        ]
    )


def test_short_firewall_blocks_3m_up_and_permits_a_turn_fast_track():
    df_1m = _make_bear_1m([1.020, 1.018, 1.016, 1.014, 1.012, 1.010, 1.008, 1.005, 1.002, 0.996])
    # 3M midline pointing UP -> normally forbidden
    df_3m_up = _make_3m([0.980, 0.985, 0.990])
    ok, code, zh, _ = evaluate_lobster_symmetric_firewall("SHORT", df_1m, df_3m_up, 0.996)
    assert ok is False
    assert code == "BLOCKED_LOBSTER_SHORT_3M_UP_FORBIDDEN"
    assert zh == "3M結構向上禁空"

    # A-turn fast track: 3M midline UP, but last bar broke cleanly below 3M midline + 2 bear bars + MA bear
    df_3m_break = _make_3m([0.995, 0.998, 1.000])
    ok2, code2, _, det2 = evaluate_lobster_symmetric_firewall("SHORT", df_1m, df_3m_break, 0.996)
    assert ok2 is True
    assert code2 == "PERMIT_LOBSTER_SHORT_FIREWALL"
    assert det2["a_turn_fast_track"] is True


def test_short_firewall_blocks_lower_wick_chase_and_narrow_room():
    df_1m_wick = _make_bear_1m([1.020, 1.018, 1.016, 1.014, 1.012, 1.010, 1.008, 1.006, 1.004, 1.002], lower_wick=0.010)
    df_3m_dn = _make_3m([1.020, 1.015, 1.010])
    ok, code, zh, _ = evaluate_lobster_symmetric_firewall("SHORT", df_1m_wick, df_3m_dn, 1.002)
    assert ok is False
    assert code == "BLOCKED_LOBSTER_SHORT_LOWER_WICK_CHASE"
    assert zh == "長下影防追空"


def test_duplicate_lock_frequency_breaker_and_cooldown_rules():
    df_1m = _make_bear_1m([1.020, 1.018, 1.016, 1.014, 1.012, 1.010, 1.008, 1.006, 1.004, 1.000])
    df_3m = _make_3m([1.020, 1.015, 1.010])
    now_ms = 1_700_000_600_000

    # 1. Duplicate lock (open orders > 0)
    ok, code, zh, _ = evaluate_lobster_symmetric_firewall(
        "SHORT", df_1m, df_3m, 1.000, open_orders_count=1, now_ms=now_ms,
    )
    assert not ok and code == "BLOCKED_LOBSTER_DUPLICATE_ENTRY_LOCK" and zh == "防重複開倉鎖定"

    # 2. Frequency circuit breaker (2 entries in 15m)
    ok, code, zh, _ = evaluate_lobster_symmetric_firewall(
        "SHORT", df_1m, df_3m, 1.000,
        recent_entry_timestamps_ms=[now_ms - 60_000, now_ms - 120_000],
        now_ms=now_ms,
    )
    assert not ok and code == "BLOCKED_LOBSTER_FREQUENCY_CIRCUIT_BREAKER" and zh == "頻繁交易熔斷"

    # 3. Same-side cooldown (bars_since_last_exit < 2)
    ok, code, zh, _ = evaluate_lobster_symmetric_firewall(
        "SHORT", df_1m, df_3m, 1.000,
        last_closed_side="SHORT", bars_since_last_exit=1, now_ms=now_ms,
    )
    assert not ok and code == "BLOCKED_LOBSTER_SAME_SIDE_COOLDOWN" and zh == "平倉冷卻中"

    # 4. Opposite-side flip (closed LONG -> open SHORT) bypasses same-side 2-bar cooldown
    ok, code, _, _ = evaluate_lobster_symmetric_firewall(
        "SHORT", df_1m, df_3m, 1.000,
        last_closed_side="LONG", bars_since_last_exit=1, now_ms=now_ms,
    )
    assert ok and code == "PERMIT_LOBSTER_SHORT_FIREWALL"

    # 5. Data recovery wait 1 closed bar
    ok, code, zh, _ = evaluate_lobster_symmetric_firewall(
        "SHORT", df_1m, df_3m, 1.000,
        recovered_from_data_suspended_bars=0, now_ms=now_ms,
    )
    assert not ok and code == "BLOCKED_LOBSTER_WAIT_DATA_RECOVERY_BAR" and zh == "斷線恢復穩定中"


def test_zh_labels_complete():
    assert len(LOBSTER_FIREWALL_ZH_LABELS) >= 14


def test_midline_exit_veto_closed_bar_slope_3m_hold_and_color():
    from core.services.exits.lobster_three_layer_exit import lobster_midline_exit_veto_reason

    # 1. Green candle (bullish) must never close LONG
    df_1m_green = _df_bars([
        {"open": 1.000, "close": 1.002, "kc_middle": 1.005, "atr": 0.004, "is_closed": True},
        {"open": 1.002, "close": 1.001, "kc_middle": 1.003, "atr": 0.004, "is_closed": True},
        {"open": 1.000, "close": 1.003, "kc_middle": 1.000, "atr": 0.004, "is_closed": True},
    ])
    assert lobster_midline_exit_veto_reason(df_1m_green, None, "LONG") == "VETO_EXIT_LONG_BULL_CANDLE"

    # 2. 1-tick midline noise (not 2 consecutive down bars & delta < threshold) is vetoed
    df_1m_noise = _df_bars([
        {"open": 1.000, "close": 1.001, "kc_middle": 1.0000, "atr": 0.004, "is_closed": True},
        {"open": 1.001, "close": 1.002, "kc_middle": 1.0002, "atr": 0.004, "is_closed": True},
        {"open": 1.002, "close": 1.001, "kc_middle": 1.0001, "atr": 0.004, "is_closed": True},
        # Forming unclosed bar with big drop must be ignored
        {"open": 1.001, "close": 0.990, "kc_middle": 0.9950, "atr": 0.004, "is_closed": False},
    ])
    assert lobster_midline_exit_veto_reason(df_1m_noise, None, "LONG") == "VETO_EXIT_1M_MIDLINE_NOISE_FLAT"

    # 3. 3M midline UP & close above 3M midline -> HOLD LONG (veto premature exit)
    df_1m_down = _df_bars([
        {"open": 1.010, "close": 1.008, "kc_middle": 1.009, "atr": 0.004, "is_closed": True},
        {"open": 1.008, "close": 1.006, "kc_middle": 1.007, "atr": 0.004, "is_closed": True},
        {"open": 1.006, "close": 1.004, "kc_middle": 1.005, "atr": 0.004, "is_closed": True},
    ])
    df_3m_up = _make_3m([0.995, 0.998, 1.002])
    assert lobster_midline_exit_veto_reason(df_1m_down, df_3m_up, "LONG") == "VETO_EXIT_LONG_3M_STRUCTURE_HOLD"

    # 3b. Price breaks below 3M midline -> allow LONG exit
    df_3m_broken = _make_3m([1.000, 1.003, 1.005])
    assert lobster_midline_exit_veto_reason(df_1m_down, df_3m_broken, "LONG") is None

    # 3c. Symmetric SHORT: 3M midline DOWN & close below 3M midline -> HOLD SHORT
    df_1m_up = _df_bars([
        {"open": 0.990, "close": 0.992, "kc_middle": 0.991, "atr": 0.004, "is_closed": True},
        {"open": 0.992, "close": 0.994, "kc_middle": 0.993, "atr": 0.004, "is_closed": True},
        {"open": 0.994, "close": 0.996, "kc_middle": 0.995, "atr": 0.004, "is_closed": True},
    ])
    df_3m_dn = _make_3m([1.005, 1.002, 0.998])
    assert lobster_midline_exit_veto_reason(df_1m_up, df_3m_dn, "SHORT") == "VETO_EXIT_SHORT_3M_STRUCTURE_HOLD"

    # 4. Peak/Valley take-profit is exempt from 3M structure hold
    assert lobster_midline_exit_veto_reason(df_1m_down, df_3m_up, "LONG", "KC_OUTER_PEAK_TURN") is None
    assert lobster_midline_exit_veto_reason(df_1m_up, df_3m_dn, "SHORT", "KC_OUTER_VALLEY_TURN") is None


def test_layer1_tick_emergency_exit_and_layer2_smart_flip():
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_tick_emergency_exit
    from core.services.entry_firewall import evaluate_lobster_smart_flip

    df_1m = _df_bars([
        {"open": 1.000, "close": 1.002, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.004, "is_closed": True},
        {"open": 1.002, "close": 1.004, "kc_middle": 1.002, "kc_upper": 1.012, "kc_lower": 0.992, "atr": 0.004, "is_closed": True},
    ])
    df_3m_up = _make_3m([0.995, 0.998, 1.001])

    # 1. Hard stop (0.9%+ loss) ignores all hold protections
    pos_long = {"side": "LONG", "entry_price": 1.000, "extra": {}}
    ev_hs = evaluate_lobster_tick_emergency_exit(pos_long, df_1m, df_3m_up, 0.990)
    assert ev_hs is not None and ev_hs["reason"] == "EMERGENCY_HARD_STOP_LONG" and ev_hs["zh_label"] == "硬止損緊急平多"

    # 2. Five-tier trailing TP: Tier 1 (3% lock 1%) on LONG & Tier 5 anti-washout + flash crash on SHORT
    pos_t1 = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "extra": {"peak_net_roi_pct": 4.0}}
    ev_t1 = evaluate_lobster_tick_emergency_exit(pos_t1, df_1m, df_3m_up, 1.002)  # ~0.5% net ROI < 1.0% floor
    assert ev_t1 is not None and ev_t1["reason"] == "EMERGENCY_TIER1_LOCK_LONG" and ev_t1["zh_label"] == "1階鎖利(3%保1%)平多"

    # Tier 5 anti-washout: peak 15%, current ~8% (drawback > 40%), but closed 1M still above 1M midline -> HOLD
    pos_t5_hold = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "extra": {"peak_net_roi_pct": 15.0}}
    df_1m_above_mid = _df_bars([
        {"open": 1.015, "close": 1.017, "kc_middle": 1.010, "kc_upper": 1.030, "kc_lower": 0.990, "atr": 0.004, "is_closed": True},
    ])
    ev_t5_hold = evaluate_lobster_tick_emergency_exit(pos_t5_hold, df_1m_above_mid, df_3m_up, 1.017)
    assert ev_t5_hold is None

    # Tier 5 structure break: peak 15%, current ~8% (< 9%), AND closed 1M below 1M midline -> EXIT
    df_1m_below_mid = _df_bars([
        {"open": 1.020, "close": 1.017, "kc_middle": 1.019, "kc_upper": 1.035, "kc_lower": 0.995, "atr": 0.004, "is_closed": True},
    ])
    ev_t5_brk = evaluate_lobster_tick_emergency_exit(pos_t5_hold, df_1m_below_mid, df_3m_up, 1.017)
    assert ev_t5_brk is not None and ev_t5_brk["reason"] == "EMERGENCY_TIER5_MIDLINE_TRAIL_LONG" and ev_t5_brk["zh_label"] == "5階破軌回吐40%止盈平多"

    # Tier 5 flash crash safety net (SHORT symmetric): peak 20%, current ~5% (< 9%) -> tick-level EXIT even above midline
    pos_t5_fc = {"side": "SHORT", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "extra": {"peak_net_roi_pct": 20.0}}
    ev_t5_fc = evaluate_lobster_tick_emergency_exit(pos_t5_fc, df_1m_below_mid, df_3m_up, 0.989)
    assert ev_t5_fc is not None and ev_t5_fc["reason"] == "EMERGENCY_TIER5_FLASH_CRASH_SHORT" and ev_t5_fc["zh_label"] == "5階閃崩硬底線平空"

    # 3. Band breach emergency exit on SHORT (price breaks above 1M KC upper)
    pos_short = {"side": "SHORT", "entry_price": 1.008, "extra": {}}
    ev_bb = evaluate_lobster_tick_emergency_exit(pos_short, df_1m, df_3m_up, 1.013)
    assert ev_bb is not None and ev_bb["reason"] == "EMERGENCY_BAND_BREACH_SHORT" and ev_bb["allow_smart_flip"] is True

    # 4. Smart flip fakeout fast exit
    pos_flip = {"side": "LONG", "entry_price": 1.005, "extra": {"is_smart_flip_entry": True}}
    df_1m_fakeout = _df_bars([
        {"open": 1.005, "close": 1.000, "kc_middle": 1.003, "kc_upper": 1.012, "kc_lower": 0.992, "atr": 0.004, "is_closed": True},
    ])
    ev_fk = evaluate_lobster_tick_emergency_exit(pos_flip, df_1m_fakeout, df_3m_up, 1.001)
    assert ev_fk is not None and ev_fk["reason"] == "EMERGENCY_SMART_FLIP_FAKEOUT_EXIT"

    # 5. Layer 2 Smart Flip: allow within 1.5x KC width, block when overextended (> 1.5x width)
    ok_f, code_f, _, _ = evaluate_lobster_smart_flip("LONG", "EMERGENCY_BAND_BREACH_SHORT", df_1m, df_3m_up, 1.015)
    assert ok_f is True and code_f == "PERMIT_SMART_FLIP_LONG"

    ok_hi, code_hi, zh_hi, _ = evaluate_lobster_smart_flip("LONG", "EMERGENCY_BAND_BREACH_SHORT", df_1m, df_3m_up, 1.050)
    assert ok_hi is False and code_hi == "BLOCKED_SMART_FLIP_HIGH_BIAS_LONG" and zh_hi == "高乖離防追多"

    # 6. Whipsaw 5-bar cooldown & hard-stop 3-bar cooldown
    ok_w, code_w, zh_w, _ = evaluate_lobster_smart_flip("LONG", "EMERGENCY_BAND_BREACH_SHORT", df_1m, df_3m_up, 1.015, whipsaw_cooldown_remaining_bars=3)
    assert ok_w is False and code_w == "BLOCKED_WHIPSAW_GLOBAL_COOLDOWN" and zh_w == "連環雙巴熔斷冷卻"

    ok_hc, code_hc, zh_hc, _ = evaluate_lobster_smart_flip("LONG", "EMERGENCY_HARD_STOP_SHORT", df_1m, df_3m_up, 1.015, bars_since_hard_stop=1)
    assert ok_hc is False and code_hc == "BLOCKED_HARD_STOP_COOLDOWN" and zh_hc == "止損冷卻觀察中"


def test_ma1_ma3_midline_breakout_and_3bar_fakeout_exit():
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_tick_emergency_exit

    # MA1/MA3 rising but not both above 1M KC midline -> blocked with MA1/3未站上中軌禁多
    df_1m_below = _df_bars([
        {"open_time": 1_700_000_000_000 + i * 60_000, "open": 0.993 + i * 0.001, "high": 0.995 + i * 0.001, "low": 0.992 + i * 0.001, "close": 0.994 + i * 0.001, "kc_middle": 1.001 + i * 0.0002, "kc_upper": 1.020, "kc_lower": 0.980, "atr": 0.004, "is_closed": True}
        for i in range(6)
    ])
    ok_l, code_l, zh_l, _ = evaluate_lobster_symmetric_firewall("LONG", df_1m_below, None, 0.999)
    assert ok_l is False and code_l == "BLOCKED_LOBSTER_LONG_MA1_MA3_NOT_ABOVE_MID" and zh_l == "MA1/3未站上中軌禁多"

    # 3-bar fakeout fast exit after early entry
    pos_early = {
        "side": "LONG",
        "entry_price": 1.004,
        "entry_kline_open_time": 1_700_000_000_000,
        "extra": {},
    }
    df_1m_3bar = _df_bars([
        {"open_time": 1_700_000_000_000, "open": 1.002, "close": 1.004, "kc_middle": 1.002, "kc_upper": 1.012, "kc_lower": 0.992, "atr": 0.004, "is_closed": True},
        {"open_time": 1_700_000_060_000, "open": 1.004, "close": 1.003, "kc_middle": 1.002, "kc_upper": 1.012, "kc_lower": 0.992, "atr": 0.004, "is_closed": True},
        {"open_time": 1_700_000_120_000, "open": 1.003, "close": 1.001, "kc_middle": 1.002, "kc_upper": 1.012, "kc_lower": 0.992, "atr": 0.004, "is_closed": True},
    ])
    ev_fake = evaluate_lobster_tick_emergency_exit(pos_early, df_1m_3bar, None, 1.001)
    assert ev_fake is not None and ev_fake["reason"] == "EARLY_BREAKOUT_FAKEOUT_EXIT" and ev_fake["zh_label"] == "假突破快速撤退"


def test_5m_ema_slope_only_no_position_comparison():
    df_1m_bear = _make_bear_1m([1.020, 1.018, 1.016, 1.014, 1.012, 1.010, 1.008, 1.006, 1.004, 1.000])
    df_3m_dn = _make_3m([1.020, 1.015, 1.010])

    # 5M EMA value is still ABOVE 1M/3M (lagging at 1.050), but slope is flat/down -> MUST PERMIT SHORT
    df_5m_lag_flat = _df_bars([{"ema7": 1.0500}, {"ema7": 1.0499}])
    ok_s, code_s, _, _ = evaluate_lobster_symmetric_firewall(
        "SHORT", df_1m_bear, df_3m_dn, 1.000, closed_5m=df_5m_lag_flat,
    )
    assert ok_s is True and code_s == "PERMIT_LOBSTER_SHORT_FIREWALL"

    # 5M EMA steeply pointing UP -> BLOCK SHORT with 5M中軌仍向上支撐禁空
    df_5m_steep_up = _df_bars([{"ema7": 1.0000}, {"ema7": 1.0020}])
    ok_su, code_su, zh_su, _ = evaluate_lobster_symmetric_firewall(
        "SHORT", df_1m_bear, df_3m_dn, 1.000, closed_5m=df_5m_steep_up,
    )
    assert ok_su is False and code_su == "BLOCKED_LOBSTER_5M_EMA_STEEP_UP_SHORT" and zh_su == "5M中軌仍向上支撐禁空"

    # 5M EMA steeply pointing DOWN -> BLOCK LONG with 5M中軌仍向下壓制禁多
    df_5m_steep_dn = _df_bars([{"ema7": 1.0020}, {"ema7": 1.0000}])
    ok_ld, code_ld, zh_ld, _ = evaluate_lobster_symmetric_firewall(
        "LONG", df_1m_bear, df_3m_dn, 1.000, closed_5m=df_5m_steep_dn,
    )
    assert ok_ld is False and code_ld == "BLOCKED_LOBSTER_5M_EMA_STEEP_DOWN_LONG" and zh_ld == "5M中軌仍向下壓制禁多"


def test_kc_room_1_8x_dual_price_and_smart_flip_exempt():
    from core.services.entry_firewall import evaluate_lobster_smart_flip

    # Double-price check on SHORT: close is fine, but live quote is within 1.8x round-trip fee of kc_lower -> blocked
    df_1m_tight = _make_bear_1m([1.020, 1.018, 1.016, 1.014, 1.012, 1.010, 1.008, 1.006, 1.004, 1.000])
    df_1m_tight["kc_lower"] = 0.9990  # room_quote = 0.0010 <= 1.8 * (2 * 0.0005 * 1.0) = 0.0018
    df_3m_dn = _make_3m([1.020, 1.015, 1.010])
    ok_t, code_t, zh_t, _ = evaluate_lobster_symmetric_firewall("SHORT", df_1m_tight, df_3m_dn, 1.000, fee_rate=0.0005)
    assert ok_t is False and code_t == "BLOCKED_LOBSTER_KC_ROOM_BELOW_FEE_1_8X" and zh_t == "通道空間不足1.8倍手續費"

    # Smart flip after band breach is exempt from 1M KC room limit
    ok_sf, code_sf, _, _ = evaluate_lobster_smart_flip("SHORT", "EMERGENCY_BAND_BREACH_LONG", df_1m_tight, df_3m_dn, 1.000)
    assert ok_sf is True and code_sf == "PERMIT_SMART_FLIP_SHORT"


def test_ma1_ma3_dual_slope_symmetric_veto():
    # LONG: MA1/MA3 above midline, but MA1 turned down -> MA1/3向下禁多
    df_1m_long_turn = _df_bars([
        {"open_time": 1_700_000_000_000 + i * 60_000, "open": c - 0.001, "high": c + 0.001, "low": c - 0.002, "close": c, "kc_middle": 0.989 + i * 0.0002, "kc_upper": 1.030, "kc_lower": 0.970, "atr": 0.004, "is_closed": True}
        for i, c in enumerate([1.000, 1.002, 1.004, 1.006, 1.008, 1.007])
    ])
    ok_l, code_l, zh_l, _ = evaluate_lobster_symmetric_firewall("LONG", df_1m_long_turn, None, 1.007)
    assert ok_l is False and code_l == "BLOCKED_LOBSTER_LONG_MA1_MA3_SLOPE_DOWN" and zh_l == "MA1/3向下禁多"

    # SHORT: MA1/MA3 below midline and MA1 < MA3, but MA1 turned up -> MA1/3向上禁空
    df_1m_short_turn = _df_bars([
        {"open_time": 1_700_000_000_000 + i * 60_000, "open": c + 0.001, "high": c + 0.002, "low": c - 0.001, "close": c, "kc_middle": 1.020, "kc_upper": 1.040, "kc_lower": 0.970, "atr": 0.004, "is_closed": True}
        for i, c in enumerate([1.010, 1.008, 1.006, 1.004, 1.000, 1.001])
    ])
    ok_s, code_s, zh_s, _ = evaluate_lobster_symmetric_firewall("SHORT", df_1m_short_turn, None, 1.001)
    assert ok_s is False and code_s == "BLOCKED_LOBSTER_SHORT_MA1_MA3_SLOPE_UP" and zh_s == "MA1/3向上禁空"


def test_final_entry_gate_3s_window_and_dead_fish_3_5x_width():
    from core.services.entry_firewall import final_entry_gate

    df_1m = _make_bear_1m([1.020, 1.018, 1.016, 1.014, 1.012, 1.010, 1.008, 1.006, 1.004, 1.000])
    df_3m = _make_3m([1.020, 1.015, 1.010])
    bar_open_ms = 1_797_066_120_000

    # 1. Intrabar 19s after open (like 17:02:19 incident) -> BLOCKED_INTRABAR_WINDOW_EXPIRED
    ok_19s, code_19s, zh_19s, _ = final_entry_gate(
        "SHORT", df_1m, df_3m, 1.000, current_bar_open_ms=bar_open_ms, now_ms=bar_open_ms + 19_000,
    )
    assert ok_19s is False and code_19s == "BLOCKED_INTRABAR_WINDOW_EXPIRED" and zh_19s == "非收線前10秒禁開"

    # 2. Within first 3 seconds (1.5s) -> passes window check
    ok_2s, code_2s, _, _ = final_entry_gate(
        "SHORT", df_1m, df_3m, 1.000, current_bar_open_ms=bar_open_ms, now_ms=bar_open_ms + 1_500,
    )
    assert ok_2s is True and code_2s == "PERMIT_LOBSTER_SHORT_FIREWALL"

    # 3. Dead-fish narrow channel (total width <= 3.5x round-trip fee) -> BLOCKED_DEAD_FISH_NARROW_CHANNEL
    df_1m_dead = df_1m.copy()
    df_1m_dead["kc_upper"] = 1.0015
    df_1m_dead["kc_lower"] = 0.9985  # width = 0.0030 <= 3.5 * (2 * 0.0005 * 1.0) = 0.0035
    ok_df, code_df, zh_df, _ = final_entry_gate(
        "SHORT", df_1m_dead, df_3m, 1.000, current_bar_open_ms=bar_open_ms, now_ms=bar_open_ms + 1_000, fee_rate=0.0005,
    )
    assert ok_df is False and code_df == "BLOCKED_DEAD_FISH_NARROW_CHANNEL" and zh_df == "死魚窄通道禁開"


def test_1m_midline_direction_strict_mirror_veto():
    from core.services.entry_firewall import final_entry_gate

    # SHORT blocked when 1M KC midline is UP -> 1M中軌向上禁空
    df_1m_mid_up = _make_bear_1m([1.020, 1.018, 1.016, 1.014, 1.012, 1.010, 1.008, 1.006, 1.004, 1.000])
    df_1m_mid_up["kc_middle"] = [1.010 + i * 0.001 for i in range(10)]
    ok_s, code_s, zh_s, _ = final_entry_gate("SHORT", df_1m_mid_up, None, 1.000)
    assert ok_s is False and code_s == "BLOCKED_LOBSTER_SHORT_1M_MID_UP" and zh_s == "1M中軌向上禁空"

    # LONG blocked when 1M KC midline is DOWN -> 1M中軌向下禁多
    df_1m_mid_dn = _df_bars([
        {"open_time": 1_700_000_000_000 + i * 60_000, "open": 0.999 + i * 0.002, "high": 1.002 + i * 0.002, "low": 0.998 + i * 0.002, "close": 1.000 + i * 0.002, "kc_middle": 1.000 - i * 0.001, "kc_upper": 1.040, "kc_lower": 0.960, "atr": 0.004, "is_closed": True}
        for i in range(6)
    ])
    ok_l, code_l, zh_l, _ = final_entry_gate("LONG", df_1m_mid_dn, None, 1.010)
    assert ok_l is False and code_l == "BLOCKED_LOBSTER_LONG_1M_MID_DOWN" and zh_l == "1M中軌向下禁多"
