import numpy as np
import pandas as pd
import pytest

from core.services.market_consolidation_filter import (
    SLOPE_FLAT_PCT,
    check_entry_signal,
    evaluate_market_blacklist,
    is_market_in_consolidation,
)
from core.services.candle_data import closed_consolidation_evidence
from core.gates.central_entry_gate import CentralEntryGate


def _base_frame(size=24):
    idx = np.arange(size, dtype=float)
    close = 100.0 + idx * 0.12
    middle = 100.0 + idx * 0.10
    frame = pd.DataFrame({
        "timestamp": 1_800_000_000_000 + idx * 60_000,
        "open": close - 0.20,
        "high": close + 0.25,
        "low": close - 0.23,
        "close": close,
        "volume": np.full(size, 1000.0),
        "atr": np.full(size, 0.50),
        "adx": np.full(size, 25.0),
        "ma5": middle + 1.0,
        "ma15": middle,
        "kc_middle": middle,
        "kc_upper": middle + 2.0,
        "kc_lower": middle - 2.0,
        "is_closed": np.ones(size, dtype=bool),
    })
    return frame


def _low_volume_directional_frame(side, body_atr=0.512):
    frame = _base_frame()
    if side == "SHORT":
        for key in ("open", "close", "ma5", "ma15", "kc_middle"):
            frame[key] = 200.0 - frame[key]
        frame["high"], frame["low"] = 200.0 - frame["low"], 200.0 - frame["high"]
        frame["kc_upper"], frame["kc_lower"] = (
            200.0 - frame["kc_lower"], 200.0 - frame["kc_upper"],
        )

    last = frame.index[-1]
    close = float(frame.loc[last, "close"])
    body = body_atr * float(frame.loc[last, "atr"])
    sign = 1 if side == "LONG" else -1
    opened = close - sign * body
    frame.loc[last, ["open", "high", "low", "volume"]] = [
        opened, max(opened, close) + 0.05, min(opened, close) - 0.05, 535.9,
    ]
    return frame


def test_mock_fast_ma5_midline_traversals_are_blocked():
    frame = _base_frame()
    offsets = np.array([0.20, 0.20, -0.20, -0.20, 0.20, 0.20,
                        0.20, 0.20, 0.20, 0.20, 0.20, 0.20])
    frame.loc[12:, "ma5"] = frame.loc[12:, "ma15"].to_numpy() + offsets
    blocked, reason, details = evaluate_market_blacklist(frame, -1)
    assert blocked is True
    assert reason == "VETO_MA5_MA15_CHOP"
    assert details["cross_count_12"] >= 2
    assert is_market_in_consolidation(frame, -1) is True


def test_shared_consolidation_gate_blocks_tight_ma_gap_and_flat_contracting_kc():
    frame = _base_frame()
    frame.loc[frame.index[-1], "ma5"] = frame.iloc[-1]["ma15"] * 1.0005
    evidence = closed_consolidation_evidence(frame)
    assert evidence["is_consolidation"] is True
    assert evidence["reason"] == "VETO_MA5_MA15_TIGHT_GAP"

    frame = _base_frame()
    middle = float(frame.iloc[-1]["kc_middle"])
    frame.loc[frame.index[-5:], "kc_middle"] = middle
    frame.loc[frame.index[-5:], "kc_upper"] = middle + np.array(
        [2.5, 2.4, 2.3, 2.2, 2.1]
    )
    frame.loc[frame.index[-5:], "kc_lower"] = middle - np.array(
        [2.5, 2.4, 2.3, 2.2, 2.1]
    )
    evidence = closed_consolidation_evidence(frame)
    assert evidence["is_consolidation"] is True
    assert evidence["reason"] == "VETO_KC_CONTRACTING_FLAT"


def test_directional_ma_and_expanding_kc_are_not_consolidation():
    evidence = closed_consolidation_evidence(_base_frame())
    assert evidence is not None
    assert evidence["is_consolidation"] is False


def test_regular_ma5_wave_is_consolidation_even_without_ma_crosses():
    frame = _base_frame()
    start = frame.index[-12]
    offsets = 2.0 + 0.2 * np.sin(np.arange(12) * np.pi / 2)
    frame.loc[start:, "ma15"] = 100.0
    frame.loc[start:, "ma5"] = 100.0 + offsets

    evidence = closed_consolidation_evidence(frame)

    assert evidence is not None
    assert evidence["cross_count_12"] == 0
    assert evidence["ma5_regular_wave"] is True
    assert evidence["reason"] == "VETO_MA5_REGULAR_WAVE_CHOP"


def test_mock_kc_big_mouth_expansion_is_blocked():
    frame = _base_frame()
    frame.loc[frame.index[-1], "kc_upper"] += 6.0
    blocked, reason, details = evaluate_market_blacklist(frame, -1)
    assert blocked is True
    assert reason == "VETO_KC_BIG_MOUTH_EXPANSION"
    assert details["kc_big_mouth_ratio"] >= 2.0


def test_unclosed_signal_bar_fails_closed():
    frame = _base_frame()
    frame.loc[frame.index[-1], "is_closed"] = False
    blocked, reason, _ = evaluate_market_blacklist(frame, -1)
    assert blocked is True
    assert reason == "VETO_CONSOLIDATION_INVALID_OR_OPEN_BAR"


def test_central_entry_gate_runs_blacklist_before_signal_checks():
    frame = _base_frame()
    offsets = np.array([0.10, -0.10, 0.10, -0.10, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60])
    frame.loc[14:, "ma5"] = frame.loc[14:, "kc_middle"].to_numpy() + offsets
    result = CentralEntryGate.verify_and_authorize(
        symbol="MOCK/USDT", side="LONG", price=float(frame.iloc[-1]["close"]),
        klines_or_snapshot=frame, source="MOCK_MA_CROSS",
    )
    assert result.passed is False
    assert result.reason == "VETO_MA5_MA15_CHOP"


def test_volume_contraction_macro_conflict_and_cooldown_are_vetoes():
    frame = _base_frame()
    frame.loc[frame.index[-1], "volume"] = 700.0
    blocked, reason, _ = evaluate_market_blacklist(frame, -1)
    assert blocked and reason == "VETO_VOLUME_CONTRACTION"

    frame = _base_frame()
    blocked, reason, _ = evaluate_market_blacklist(frame, -1, side="LONG", macro_trend="BEARISH")
    assert not blocked, reason
    frame.loc[frame.index[-1], "kc_middle"] = frame.iloc[-2]["kc_middle"] - 0.1
    blocked, reason, _ = evaluate_market_blacklist(frame, -1, side="LONG", macro_trend="BULLISH")
    assert blocked and reason == "VETO_MACRO_TREND_CONFLICT"

    current_bar = int(frame.iloc[-1]["timestamp"] // 60_000)
    blocked, reason, _ = evaluate_market_blacklist(
        frame, -1, last_closed_trade={"bar_index": current_bar - 2},
    )
    assert blocked and reason == "VETO_TRADE_COOLDOWN"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize("authority", ["expansion", "meme_structural_entry"])
@pytest.mark.parametrize("body_atr", [0.3, 0.4, 0.512])
def test_confirmed_meme_structure_can_clear_volume_contraction(
    side, authority, body_atr,
):
    frame = _low_volume_directional_frame(side, body_atr)
    structural_authority = {authority: True}
    allowed = authority == "meme_structural_entry" or body_atr >= 0.4

    blocked, reason, checks = evaluate_market_blacklist(
        frame,
        side=side,
        meme_policy=True,
        **structural_authority,
    )

    assert checks["volume_ratio"] < 0.8
    assert checks["meme_structural_volume_override"] is allowed
    assert blocked is (not allowed)
    assert reason == ("PASS_MARKET_BLACKLIST" if allowed else "VETO_VOLUME_CONTRACTION")


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_meme_policy_bypasses_only_low_trend_donchian_veto(side):
    frame = _low_volume_directional_frame(side, body_atr=0.1)
    last = frame.index[-1]
    opened = float(frame.loc[last, "open"])
    close = float(frame.loc[last, "close"])
    frame.loc[last, "high"] = max(opened, close) + 0.001
    frame.loc[last, "low"] = min(opened, close) - 0.001
    frame.loc[last, "volume"] = 1000.0
    frame.loc[last, "atr"] = 0.1
    frame.loc[last, "adx"] = 14.0

    blocked, reason, checks = evaluate_market_blacklist(
        frame, -1, side=side, meme_policy=True,
    )
    assert blocked is False
    assert reason == "PASS_MARKET_BLACKLIST"
    assert checks["meme_donchian_low_trend_override"] is True

    blocked, reason, _ = evaluate_market_blacklist(
        frame, -1, side=side, meme_policy=False,
    )
    assert blocked is True
    assert reason == "VETO_DONCHIAN_RANGE_LOW_TREND"


def test_flat_kc_midline_alone_does_not_classify_consolidation():
    frame = _base_frame()
    flat_middle = float(frame.iloc[-11]["kc_middle"])
    frame.loc[frame.index[-10:], "kc_middle"] = flat_middle

    blocked, reason, checks = evaluate_market_blacklist(
        frame,
        side="LONG",
        is_breakout=True,
        independent_kc_direction=True,
        meme_policy=True,
        meme_low_trend_override=True,
        expansion=True,
        meme_structural_entry=True,
        strict_consolidation=True,
    )

    assert blocked is False
    assert reason == "PASS_MARKET_BLACKLIST"
    assert checks["kc_middle_net_slope_pct"] == 0.0


def test_single_flat_kc_slope_alone_does_not_classify_consolidation():
    frame = _base_frame()
    frame.loc[frame.index[-1], "kc_middle"] = frame.iloc[-2]["kc_middle"]

    blocked, reason, checks = evaluate_market_blacklist(
        frame,
        side="LONG",
        is_breakout=True,
        expansion=True,
        strict_consolidation=True,
    )

    assert blocked is False
    assert reason == "PASS_MARKET_BLACKLIST"
    assert checks["kc_middle_net_slope_pct"] > SLOPE_FLAT_PCT
    assert checks["kc_middle_slope_atr"] == 0.0


def test_strict_regime_blocks_meme_donchian_range_even_with_expansion():
    frame = _low_volume_directional_frame("LONG", body_atr=0.8)
    frame.loc[frame.index[-1], "volume"] = 1000.0
    frame.loc[frame.index[-1], "adx"] = 14.0
    frame.loc[frame.index[-1], "atr"] = 0.1

    blocked, reason, checks = evaluate_market_blacklist(
        frame,
        side="LONG",
        is_breakout=True,
        meme_policy=True,
        meme_low_trend_override=True,
        expansion=True,
        meme_structural_entry=True,
        strict_consolidation=True,
    )

    assert blocked is True
    assert reason == "VETO_DONCHIAN_RANGE_LOW_TREND"
    assert checks["inside_donchian_box"] is True
    assert checks["meme_donchian_low_trend_override"] is True


def test_strict_regime_blocks_two_ma_crosses_even_during_breakout():
    frame = _base_frame()
    offsets = np.array([0.05, -0.05, 0.05, 0.05, 0.10, 0.20, 0.30, 0.40])
    frame.loc[frame.index[-8:], "ma5"] = (
        frame.loc[frame.index[-8:], "ma15"].to_numpy() + offsets
    )

    blocked, reason, checks = evaluate_market_blacklist(
        frame,
        side="LONG",
        is_breakout=True,
        meme_policy=True,
        expansion=True,
        strict_consolidation=True,
    )

    assert blocked is True
    assert reason == "VETO_MA5_MA15_CHOP"
    assert checks["cross_count_12"] == 2


@pytest.mark.parametrize(
    "meme_policy,expansion,meme_structural_entry",
    [(False, True, False), (True, False, False)],
)
def test_volume_contraction_override_requires_meme_structure(
    meme_policy, expansion, meme_structural_entry,
):
    frame = _low_volume_directional_frame("SHORT")

    blocked, reason, checks = evaluate_market_blacklist(
        frame,
        side="SHORT",
        meme_policy=meme_policy,
        expansion=expansion,
        meme_structural_entry=meme_structural_entry,
    )

    assert blocked and reason == "VETO_VOLUME_CONTRACTION"
    assert checks["meme_structural_volume_override"] is False


@pytest.mark.parametrize("symbol", ["CAP/USDT", "1000PEPE/USDT", "龙虾/USDT"])
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize(
    "bias_atr, expect_pass",
    [(1.4966, True), (1.5001, False)],
)
def test_central_entry_gate_applies_meme_ma15_bias_limit(
    monkeypatch, symbol, side, bias_atr, expect_pass,
):
    import time
    from types import SimpleNamespace

    import core.gates.master_gate_funnel as master_gate_funnel
    import core.services.entry_methods as entry_methods
    from core.gates.central_entry_gate import CentralEntryGate

    frame = _low_volume_directional_frame(side)
    last = frame.index[-1]
    quote = float(frame.iloc[-1]["close"])
    direction = 1 if side == "LONG" else -1
    frame.loc[last, "ma15"] = quote - direction * bias_atr * float(frame.iloc[-1]["atr"])
    frame.attrs.update(
        timeframe_ms=60_000,
        snapshot_ms=time.time() * 1000,
        entry_method_context={
            "symbol": symbol,
            "entry_method_authority": "MEME_GATE_ENTRY",
        },
    )
    monkeypatch.setattr(
        entry_methods, "revalidate_entry_method",
        lambda *_args, **_kwargs: (True, "ENTRY_METHOD_REVALIDATED"),
    )
    monkeypatch.setattr(
        master_gate_funnel, "evaluate_meme_entry_frame",
        lambda *_args, **_kwargs: SimpleNamespace(
            can_execute=True, reason="PASS_MEME_GATE", details={},
        ),
    )
    monkeypatch.setattr(
        master_gate_funnel, "market_snapshot_from_frame",
        lambda *_args, **_kwargs: SimpleNamespace(),
    )
    for name in (
        "is_expansion", "is_early_long", "is_squeeze_breakout_long",
        "is_top_pivot_short",
    ):
        monkeypatch.setattr(
            master_gate_funnel.MasterGateFunnel, name,
            lambda *_args, **_kwargs: False,
        )
    monkeypatch.setattr(
        master_gate_funnel.MasterGateFunnel, "priority_channel",
        lambda *_args, **_kwargs: None,
    )

    result = CentralEntryGate.verify_and_authorize(
        symbol=symbol,
        side=side,
        price=quote,
        klines_or_snapshot=frame,
        source="UNIFIED_PIPELINE|ENTRY_METHOD|MEME_GATE_ENTRY",
    )

    assert result.checks["ma15_bias"]["max_bias_atr"] == pytest.approx(1.5)
    if expect_pass:
        assert result.passed, result.reason
        assert result.checks["market_blacklist"]["evidence"]["meme_structural_volume_override"]
    else:
        assert result.passed is False
        assert result.reason == "VETO_MA15_BIAS_EXTENSION"


@pytest.mark.parametrize("symbol", ["龙虾/USDT", "1000PEPE/USDT"])
@pytest.mark.parametrize(
    "trigger",
    [
        "TRIGGER_ALIGNED_TREND_SLOPES",
        "TRIGGER_B_BREAKDOWN_LOWER_RAIL",
        "TRIGGER_C_BREAKDOWN_LOWER_RAIL",
        "TRIGGER_OUTER_RAIL_CONTINUATION_SHORT",
    ],
)
def test_confirmed_short_continuation_allows_meme_ma15_extension(
    monkeypatch, symbol, trigger,
):
    import time
    from types import SimpleNamespace

    import core.gates.master_gate_funnel as master_gate_funnel
    import core.services.entry_methods as entry_methods

    frame = _low_volume_directional_frame("SHORT")
    last = frame.index[-1]
    quote = float(frame.loc[last, "close"])
    atr = float(frame.loc[last, "atr"])
    frame.loc[last, "ma15"] = quote + 1.8 * atr
    frame.loc[frame.index[-2], "ma15"] = float(frame.loc[last, "ma15"]) + 0.1 * atr
    bar_id = int(frame.loc[last, "timestamp"])
    event_id = f"ENTRY_METHOD|MEME_GATE_ENTRY|SHORT|{bar_id}"
    frame.attrs.update(
        timeframe_ms=60_000,
        snapshot_ms=time.time() * 1000,
        entry_method_context={
            "symbol": symbol,
            "entry_method_authority": "MEME_GATE_ENTRY",
            "entry_method_signal": {
                "side": "SHORT",
                "event_id": event_id,
                "confirmation_bar_id": bar_id,
                "trigger": trigger,
            },
            "entry_method_bar_id": bar_id,
            "entry_method_event_id": event_id,
        },
    )
    monkeypatch.setattr(
        entry_methods, "revalidate_entry_method",
        lambda *_args, **_kwargs: (True, "ENTRY_METHOD_REVALIDATED"),
    )
    monkeypatch.setattr(
        master_gate_funnel, "evaluate_meme_entry_frame",
        lambda *_args, **_kwargs: type(
            "GatePass", (), {"can_execute": True, "reason": "PASS_MEME_GATE", "details": {}},
        )(),
    )
    monkeypatch.setattr(
        master_gate_funnel, "market_snapshot_from_frame",
        lambda *_args, **_kwargs: SimpleNamespace(),
    )
    for name in (
        "is_expansion", "is_early_long", "is_squeeze_breakout_long",
        "is_top_pivot_short",
    ):
        monkeypatch.setattr(
            master_gate_funnel.MasterGateFunnel, name,
            lambda *_args, **_kwargs: False,
        )
    monkeypatch.setattr(
        master_gate_funnel.MasterGateFunnel, "priority_channel",
        lambda *_args, **_kwargs: None,
    )

    result = CentralEntryGate.verify_and_authorize(
        symbol=symbol,
        side="SHORT",
        price=quote,
        klines_or_snapshot=frame,
        source="UNIFIED_PIPELINE|ENTRY_METHOD|MEME_GATE_ENTRY",
    )

    assert result.passed, result.reason
    assert result.checks["ma15_bias"]["bias_atr"] > 1.5
    assert result.checks["ma15_bias"]["confirmed_short_continuation"] is True


@pytest.mark.parametrize(
    "symbol,side,trigger,bar_offset,event_matches",
    [
        ("CAP/USDT", "SHORT", "TRIGGER_ALIGNED_TREND_SLOPES", 0, True),
        ("龙虾/USDT", "LONG", "TRIGGER_ALIGNED_TREND_SLOPES", 0, True),
        ("龙虾/USDT", "SHORT", "TRIGGER_TOP_PIVOT_CROSS", 0, True),
        ("1000PEPE/USDT", "SHORT", "TRIGGER_ALIGNED_TREND_SLOPES", -60_000, True),
        ("龙虾/USDT", "SHORT", "TRIGGER_ALIGNED_TREND_SLOPES", 0, False),
    ],
)
def test_meme_ma15_extension_requires_fresh_short_continuation_identity(
    symbol, side, trigger, bar_offset, event_matches,
):
    frame = _low_volume_directional_frame("SHORT")
    bar_id = int(frame.iloc[-1]["timestamp"])
    event_id = "ENTRY_METHOD|MEME_GATE_ENTRY|SHORT|fresh"
    context_event_id = event_id if event_matches else "stale-event"
    signal_bar_id = bar_id + bar_offset
    context = {
        "entry_method_authority": "MEME_GATE_ENTRY",
        "entry_method_signal": {
            "side": side,
            "event_id": event_id,
            "confirmation_bar_id": signal_bar_id,
            "trigger": trigger,
        },
        "entry_method_bar_id": signal_bar_id,
        "entry_method_event_id": context_event_id,
    }

    assert CentralEntryGate._has_confirmed_meme_short_continuation(
        symbol, side, context, frame,
    ) is False


def test_zero_trust_entry_gate_rules_a_to_h_and_check_entry_signal():
    # Valid trend base frame -> check_entry_signal returns OPEN_LONG
    valid_df = _base_frame()
    valid_df["ma3"] = valid_df["ma5"] + 0.15
    valid_df["close"] = valid_df["ma3"] + 0.10
    valid_df["open"] = valid_df["close"] - 0.25
    valid_df["high"] = valid_df["close"] + 0.05
    valid_df["low"] = valid_df["open"] - 0.05
    res_valid = check_entry_signal(valid_df, -1, side="LONG")
    assert res_valid["action"] == "OPEN_LONG"
    assert res_valid["can_execute"] is True

    # 0. Unclosed bar (is_kline_closed == False) -> 100% ACTION: PASS
    unclosed_df = valid_df.copy()
    unclosed_df.loc[unclosed_df.index[-1], "is_closed"] = False
    res_unclosed = check_entry_signal(unclosed_df, -1, side="LONG")
    assert res_unclosed["action"] == "PASS"
    assert res_unclosed["reason"] == "VETO_BAR_NOT_CLOSED"
    assert is_market_in_consolidation(unclosed_df, -1) is True

    # Rule A: Flat MA3 / KC Middle -> ACTION: PASS
    flat_df = valid_df.copy()
    flat_df.loc[flat_df.index[-10:], "ma3"] = 102.0
    res_a = check_entry_signal(flat_df, -1, side="LONG")
    assert res_a["action"] == "PASS"
    assert res_a["reason"] == "WAIT_NO_VALID_CROSS_OR_BREAKOUT"

    # Rule B: MA5 / MA15 crosses at least twice in the shared 12-bar window.
    wave_df = valid_df.copy()
    wave_offsets = np.array([0.20, -0.20, 0.25, -0.25, 0.30, 0.35, 0.40, 0.50])
    wave_df.loc[wave_df.index[-8:], "ma5"] = (
        wave_df.loc[wave_df.index[-8:], "ma15"].to_numpy() + wave_offsets
    )
    res_b = check_entry_signal(wave_df, -1, side="LONG")
    assert res_b["action"] == "PASS"
    assert res_b["reason"] == "VETO_MA5_MA15_CHOP"
    assert res_b["details"]["cross_count_12"] >= 2

    # Rule C: KC Big Mouth (Bandwidth >= 2.0x average bandwidth) -> ACTION: PASS
    horn_df = valid_df.copy()
    horn_df.loc[horn_df.index[-1], "kc_upper"] += 6.0
    res_c = check_entry_signal(horn_df, -1, side="LONG")
    assert res_c["action"] == "PASS"
    assert res_c["reason"] == "VETO_KC_BIG_MOUTH_EXPANSION"
    assert res_c["details"]["kc_big_mouth_ratio"] >= 2.0

    # Rule D: Donchian Range Box + Low ADX (< 20) & Low ATR -> ACTION: PASS
    box_df = valid_df.copy()
    box_df.loc[box_df.index[-2], "high"] = float(box_df.iloc[-1]["close"]) + 1.0
    box_df.loc[box_df.index[-2], "low"] = float(box_df.iloc[-1]["close"]) - 1.0
    box_df.loc[box_df.index[-1], "adx"] = 14.0
    box_df.loc[box_df.index[-1], "atr"] = 0.10
    res_d = check_entry_signal(box_df, -1, side="LONG")
    assert res_d["action"] == "PASS"
    assert res_d["reason"] == "VETO_DONCHIAN_RANGE_LOW_TREND"

    # Rule E: Volume Contraction (< 0.8x 5-bar MA) -> ACTION: PASS
    vol_df = valid_df.copy()
    vol_df.loc[vol_df.index[-1], "volume"] = 600.0
    res_e = check_entry_signal(vol_df, -1, side="LONG")
    assert res_e["action"] == "PASS"
    assert res_e["reason"] == "VETO_VOLUME_CONTRACTION"

    # Rule F: Long Wick Spinning Top / Doji (total wick > 2.0x body) -> ACTION: PASS
    wick_df = valid_df.copy()
    last_idx = wick_df.index[-1]
    c_val = float(wick_df.loc[last_idx, "close"])
    wick_df.loc[last_idx, "open"] = c_val - 0.10
    wick_df.loc[last_idx, "high"] = c_val + 0.25
    wick_df.loc[last_idx, "low"] = c_val - 0.30
    res_f = check_entry_signal(wick_df, -1, side="LONG")
    assert res_f["action"] == "PASS"
    assert res_f["reason"] == "VETO_LONG_WICK_DOJI"

    # Rule G: Macro / HTF KC Trend Conflict -> ACTION: PASS
    htf_df = valid_df.copy()
    htf_df["macro_kc_middle_slope"] = -0.25
    res_g = check_entry_signal(htf_df, -1, side="LONG")
    assert res_g["action"] == "PASS"
    assert res_g["reason"] == "VETO_MACRO_TREND_CONFLICT"

    # Rule H: Trade Cooldown (< 3 bars since last exit) -> ACTION: PASS
    res_h = check_entry_signal(valid_df, -1, side="LONG", bars_since_last_exit=1, cooldown_bars=3)
    assert res_h["action"] == "PASS"
    assert res_h["reason"] == "VETO_TRADE_COOLDOWN"
    assert res_h["details"]["bars_since_exit"] == 1


def test_meme_dead_chop_still_blocks_midline_and_ma_crossings():
    """妖幣豁免低趨勢 Donchian 規則，但均線糾纏仍須攔截。"""
    df = _base_frame()
    df["adx"] = 13.38
    # 1. 盤整以 MA5/MA15 交叉作為共同黑名單，含 breakout/meme 通道。
    mid_chop = df.copy()
    mid_offsets = np.array([0.05, -0.05, 0.05, -0.05, 0.05, -0.05, 0.05, 0.08, 0.10, 0.12])
    mid_chop.loc[mid_chop.index[-10:], "ma5"] = (
        mid_chop.loc[mid_chop.index[-10:], "kc_middle"].to_numpy() + mid_offsets
    )
    blocked_mid, reason_mid, _ = evaluate_market_blacklist(
        mid_chop, -1, side="LONG", meme_policy=True, is_breakout=True, meme_structural_entry=True,
    )
    assert blocked_mid is True
    assert reason_mid == "VETO_MA5_MA15_CHOP"

    # 2. MA5/MA15 crosses >= 2 in the shared 12-bar window.
    ma_chop = df.copy()
    wave_offsets = np.array([0.12, -0.12, 0.12, -0.12, 0.12, 0.14, 0.16, 0.18])
    ma_chop.loc[ma_chop.index[-8:], "ma5"] = (
        ma_chop.loc[ma_chop.index[-8:], "ma15"].to_numpy() + wave_offsets
    )
    blocked_ma, reason_ma, _ = evaluate_market_blacklist(
        ma_chop, -1, side="LONG", meme_policy=True, is_breakout=True, meme_structural_entry=True,
    )
    assert blocked_ma is True
    assert reason_ma == "VETO_MA5_MA15_CHOP"

