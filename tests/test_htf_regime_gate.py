"""大週期三態 Gate 單元測試（htf_regime_gate.py）

驗證：
1. 三態分類正確性（BULLISH / BEARISH / CHOP）
2. 多空鏡像對稱（LONG 與 SHORT 條件完全對稱）
3. CHOP 一票否決（禁開任何倉）
4. 位置過濾（天花板追多 / 地板追空禁止）
5. 持倉屏蔽小週期平倉邏輯
"""
import math
import time
import pytest
import pandas as pd

from core.gates.htf_regime_gate import (
    classify_htf_three_state,
    evaluate_htf_regime_entry_gate,
    is_htf_holding_lock_active,
)
from core.gates.htf_trend_lock import evaluate_htf_only_entry


# ──────────────────────────────────────────────────────────────────────────────
# 測試輔助：建立模擬 15m DataFrame
# ──────────────────────────────────────────────────────────────────────────────

def _make_df(
    close: float,
    ema15: float,
    ema15_prev: float,
    ema40: float,
    ema40_prev: float,
    kc_mid: float = 0.0,
    kc_upper: float = 0.0,
    kc_lower: float = 0.0,
    atr: float = 0.001,
) -> pd.DataFrame:
    """建立兩列的模擬 15m DataFrame（prev + current）。"""
    rows = [
        {
            "close": close * 0.995,  # prev 收盤（輕微偏低）
            "ma15": ema15_prev,
            "ema40": ema40_prev,
            "kc_middle": kc_mid * 0.998 if kc_mid else ema15_prev,
            "kc_upper": kc_upper * 0.998 if kc_upper else ema15_prev * 1.02,
            "kc_lower": kc_lower * 0.998 if kc_lower else ema15_prev * 0.98,
            "atr": atr,
        },
        {
            "close": close,
            "ma15": ema15,
            "ema40": ema40,
            "kc_middle": kc_mid if kc_mid else ema15,
            "kc_upper": kc_upper if kc_upper else ema15 * 1.02,
            "kc_lower": kc_lower if kc_lower else ema15 * 0.98,
            "atr": atr,
        },
    ]
    frame = pd.DataFrame(rows)
    # These synthetic rows represent completed HTF candles. Production data must
    # carry an equivalent trusted closed-candle marker before regime evaluation.
    frame.attrs["is_closed_only"] = True
    return frame


# ──────────────────────────────────────────────────────────────────────────────
# 1. 三態分類基本測試
# ──────────────────────────────────────────────────────────────────────────────

class TestClassifyHtfThreeState:

    def test_bullish_ema15_above_ema40_rising(self):
        """EMA15 > EMA40 且斜率向上 → BULLISH"""
        price = 0.01500
        df = _make_df(
            close=price,
            ema15=0.01490, ema15_prev=0.01480,  # 斜率向上
            ema40=0.01450, ema40_prev=0.01448,  # EMA40 低於 EMA15
        )
        state, reason, details = classify_htf_three_state(df)
        assert state == "BULLISH", f"期望 BULLISH，實得 {state}: {reason}"

    def test_bearish_ema15_below_ema40_falling(self):
        """EMA15 < EMA40 且斜率向下 → BEARISH（與 BULLISH 鏡像）"""
        price = 0.01400
        df = _make_df(
            close=price,
            ema15=0.01420, ema15_prev=0.01430,  # 斜率向下
            ema40=0.01460, ema40_prev=0.01462,  # EMA40 高於 EMA15
        )
        state, reason, details = classify_htf_three_state(df)
        assert state == "BEARISH", f"期望 BEARISH，實得 {state}: {reason}"

    def test_chop_ema15_close_to_ema40(self):
        """EMA15 ≈ EMA40（差距 < 0.03%）→ CHOP"""
        base = 0.01450
        df = _make_df(
            close=base,
            ema15=base * 1.0001,  # 差距僅 0.01%，小於門檻 0.03%
            ema15_prev=base * 1.0001,
            ema40=base,
            ema40_prev=base,
        )
        state, reason, details = classify_htf_three_state(df)
        assert state == "CHOP", f"期望 CHOP，實得 {state}: {reason}"

    def test_chop_crossing_ema15_ema40(self):
        """EMA15 與 EMA40 交叉中（上一根 EMA15 < EMA40，本根 EMA15 > EMA40）→ CHOP"""
        df = _make_df(
            close=0.01455,
            ema15=0.01455, ema15_prev=0.01445,  # 本根 EMA15 > EMA40 但剛剛交叉
            ema40=0.01450, ema40_prev=0.01452,
        )
        # 此案例 spread_ratio = (0.01455-0.01450)/0.01450 ≈ 0.034%，剛好超過 0.03%
        # 且斜率正在向上，應評為 BULLISH（剛突破）
        # 設定一個確定 CHOP 的案例（差距 < MIN_DIVERGE_RATIO）
        df2 = _make_df(
            close=0.01450,
            ema15=0.014502, ema15_prev=0.014501,  # 差距極小
            ema40=0.014500, ema40_prev=0.014499,
        )
        state, reason, _ = classify_htf_three_state(df2)
        assert state == "CHOP", f"期望 CHOP（極小差距），實得 {state}"

    def test_unknown_when_no_data(self):
        """無資料時返回 UNKNOWN"""
        state, reason, details = classify_htf_three_state(None, None, None)
        assert state == "UNKNOWN"


# ──────────────────────────────────────────────────────────────────────────────
# 2. 多空鏡像對稱測試
# ──────────────────────────────────────────────────────────────────────────────

class TestMirrorSymmetry:

    def test_long_allowed_in_bullish(self):
        """BULLISH 狀態下允許開多"""
        df = _make_df(
            close=0.01500, ema15=0.01490, ema15_prev=0.01480,
            ema40=0.01450, ema40_prev=0.01448,
            kc_mid=0.01490, kc_upper=0.01550, kc_lower=0.01430,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("LONG", df, current_price=0.01495)
        assert allowed, f"期望 LONG 在 BULLISH 下允許，實得拒絕: {reason}"

    def test_short_blocked_in_bullish(self):
        """BULLISH 狀態下禁止開空（順勢鐵律）"""
        df = _make_df(
            close=0.01500, ema15=0.01490, ema15_prev=0.01480,
            ema40=0.01450, ema40_prev=0.01448,
            kc_mid=0.01490, kc_upper=0.01550, kc_lower=0.01430,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("SHORT", df, current_price=0.01495)
        assert not allowed, "期望 SHORT 在 BULLISH 下被禁止"
        assert "禁止開空" in reason

    def test_short_allowed_in_bearish(self):
        """BEARISH 狀態下允許開空（與 LONG in BULLISH 鏡像對稱）"""
        df = _make_df(
            close=0.01400, ema15=0.01420, ema15_prev=0.01430,
            ema40=0.01460, ema40_prev=0.01462,
            kc_mid=0.01420, kc_upper=0.01480, kc_lower=0.01360,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("SHORT", df, current_price=0.01415)
        assert allowed, f"期望 SHORT 在 BEARISH 下允許，實得拒絕: {reason}"

    def test_long_blocked_in_bearish(self):
        """BEARISH 狀態下禁止開多（與 SHORT blocked in BULLISH 鏡像對稱）"""
        df = _make_df(
            close=0.01400, ema15=0.01420, ema15_prev=0.01430,
            ema40=0.01460, ema40_prev=0.01462,
            kc_mid=0.01420, kc_upper=0.01480, kc_lower=0.01360,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("LONG", df, current_price=0.01415)
        assert not allowed, "期望 LONG 在 BEARISH 下被禁止"
        assert "禁止開多" in reason

    def test_both_blocked_in_chop(self):
        """CHOP 狀態下禁止開任何倉（多空都禁）
        
        注意：CHOP 判定依 MIN_DIVERGE_RATIO=0.03%，
        spread_ratio = |ema15-ema40| / ema40 < 0.0003 才為 CHOP。
        此處設 ema15=ema40=0.01450（完全相等，spread_ratio=0.0%），確保觸發 CHOP。
        """
        df = _make_df(
            close=0.01450, ema15=0.01450000, ema15_prev=0.01450,
            ema40=0.01450000, ema40_prev=0.01450,  # 完全相等 → spread_ratio = 0% < 0.03%
            kc_mid=0.01450, kc_upper=0.01490, kc_lower=0.01410,
        )
        for side in ("LONG", "SHORT"):
            allowed, reason, _ = evaluate_htf_regime_entry_gate(side, df, current_price=0.01450)
            assert not allowed, f"期望 {side} 在 CHOP 下被禁止，實得允許: {reason}"
            assert "禁開" in reason or "糾結" in reason or "震盪" in reason


# ──────────────────────────────────────────────────────────────────────────────
# 3. 位置過濾（天花板 / 地板）
# ──────────────────────────────────────────────────────────────────────────────

class TestPositionFilter:

    def test_ceiling_block_long(self):
        """價格貼近 KC 上軌時禁止開多"""
        kc_upper = 0.01550
        kc_lower = 0.01400
        # 當前價格距上軌僅 0.001 USDT ≈ 0.065%，小於 MIN_ROOM_PCT (0.24%)
        current_price = kc_upper * 0.9990  # 距上軌約 0.1%
        df = _make_df(
            close=current_price, ema15=0.01490, ema15_prev=0.01480,
            ema40=0.01450, ema40_prev=0.01448,
            kc_mid=0.01475, kc_upper=kc_upper, kc_lower=kc_lower,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("LONG", df, current_price=current_price)
        assert not allowed, f"期望天花板追多被禁，實得允許: {reason}"
        assert "天花板" in reason

    def test_floor_block_short(self):
        """價格貼近 KC 下軌時禁止開空（與天花板追多鏡像）"""
        kc_upper = 0.01550
        kc_lower = 0.01400
        # 當前價格距下軌極近
        current_price = kc_lower * 1.0010  # 距下軌約 0.1%
        df = _make_df(
            close=current_price, ema15=0.01420, ema15_prev=0.01430,
            ema40=0.01460, ema40_prev=0.01462,
            kc_mid=0.01475, kc_upper=kc_upper, kc_lower=kc_lower,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("SHORT", df, current_price=current_price)
        assert not allowed, f"期望地板追空被禁，實得允許: {reason}"
        assert "地板" in reason

    def test_enough_room_long_allowed(self):
        """距上軌有足夠空間時允許開多"""
        kc_upper = 0.01550
        kc_lower = 0.01400
        current_price = 0.01470  # 距上軌 (0.01550-0.01470)/0.01470 ≈ 0.54% > 0.24%
        df = _make_df(
            close=current_price, ema15=0.01460, ema15_prev=0.01450,
            ema40=0.01420, ema40_prev=0.01418,
            kc_mid=0.01475, kc_upper=kc_upper, kc_lower=kc_lower,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("LONG", df, current_price=current_price)
        assert allowed, f"期望有足夠空間時允許開多，實得拒絕: {reason}"


# ──────────────────────────────────────────────────────────────────────────────
# 4. 持倉屏蔽小週期平倉邏輯
# ──────────────────────────────────────────────────────────────────────────────

class TestHoldingLock:

    def test_long_holding_bullish_blocks_ltf(self):
        """持有多單，大週期仍 BULLISH → 屏蔽小週期平倉訊號"""
        df = _make_df(
            close=0.01500, ema15=0.01490, ema15_prev=0.01480,
            ema40=0.01450, ema40_prev=0.01448,
        )
        should_block, reason = is_htf_holding_lock_active("LONG", df)
        assert should_block, f"期望多頭趨勢下屏蔽平多訊號，實得: {reason}"
        assert "阻擋平多" in reason


@pytest.mark.parametrize(
    ("side", "midline_samples", "close", "mid_1m", "mid_5m", "upper", "lower", "atr"),
    [
        ("LONG", [99.0, 100.0, 101.0], 101.2, 100.5, 100.8, 105.0, 96.0, 2.0),
        ("SHORT", [101.0, 100.0, 99.0], 98.8, 99.5, 99.2, 104.0, 95.0, 2.0),
    ],
)
def test_lobster_mapped_turn_ignores_opposing_15m_and_allows_symmetric_entry(
    side, midline_samples, close, mid_1m, mid_5m, upper, lower, atr, monkeypatch,
):
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider

    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        classmethod(lambda cls, frame: {
            "15m_big_trend": "RANGE",
            "15m_kc_trend": "RANGE",
        }),
    )
    previous_mid = mid_5m - 0.5 if side == "LONG" else mid_5m + 0.5
    five = pd.DataFrame([
        {"timestamp": 1_800_000_000_000 + i * 300_000, "close": previous_mid,
         "kc_middle": previous_mid, "kc_upper": upper, "kc_lower": lower,
         "atr": atr, "is_closed": True}
        for i in range(2)
    ] + [
        {"timestamp": 1_800_000_600_000, "close": mid_5m + (1 if side == "LONG" else -1),
         "kc_middle": mid_5m, "kc_upper": upper, "kc_lower": lower,
         "atr": atr, "is_closed": True}
    ])
    five.attrs["timeframe_ms"] = 300_000
    fifteen = pd.DataFrame([
        {"timestamp": 1_800_000_000_000 + i * 900_000, "close": 90.0,
         "kc_middle": 100.0 + i, "ema20": 100.0 + i, "ma5": 100.0 + i,
         "ma15": 100.0 + i, "ema40": 101.0 - i, "kc_upper": 110.0,
         "kc_lower": 90.0, "atr": atr, "is_closed": True}
        for i in range(2)
    ])
    fifteen.attrs["timeframe_ms"] = 900_000
    one = pd.DataFrame([{"timestamp": 1_800_000_660_000, "close": close,
                         "kc_middle": mid_1m, "is_closed": True}])
    one.attrs.update({
        "timeframe_ms": 60_000,
        "lobster_mapped_5m_turn": {
            "valid": True,
            "direction": side,
            "turn_age_1m_bars": 2,
            "samples": [
                {"bar_id": 1, "mid": value} for value in midline_samples
            ],
            "close_1m": close,
            "kc_middle_1m": mid_1m,
            "kc_middle_5m": mid_5m,
            "kc_upper_5m": upper,
            "kc_lower_5m": lower,
            "atr_5m": atr,
        },
    })

    allowed, reason, details = evaluate_htf_regime_entry_gate(
        side, fifteen, five, one, current_price=close, symbol="LOBSTER/USDT",
        current_price_timestamp=time.time(),
    )
    assert allowed, reason
    expected_direction = "UP" if side == "LONG" else "DOWN"
    assert details["lobster_5m_state"]["direction"] == expected_direction


@pytest.mark.parametrize(
    ("side", "close", "mid_1m", "mid_5m", "upper", "lower"),
    [("LONG", 101.2, 100.5, 100.8, 105.0, 96.0),
     ("SHORT", 98.8, 99.5, 99.2, 104.0, 95.0)],
)
def test_legacy_mapped_turn_cannot_authorize_without_native_5m_state(
    side, close, mid_1m, mid_5m, upper, lower,
):
    one = pd.DataFrame([{"timestamp": 1_800_000_660_000, "close": close}])
    one.attrs.update({
        "symbol": "LOBSTER/USDT",
        "timeframe_ms": 60_000,
        "snapshot_ms": time.time() * 1000,
        "lobster_mapped_5m_turn": {
            "valid": True, "direction": side, "turn_age_1m_bars": 2,
            "close_1m": close, "kc_middle_1m": mid_1m,
            "kc_middle_5m": mid_5m, "kc_upper_5m": upper,
            "kc_lower_5m": lower, "atr_5m": 2.0,
        },
    })
    result_side, reason, _ = evaluate_htf_only_entry(
        one,
        quote=close,
        quote_timestamp=time.time(),
        symbol="LOBSTER/USDT",
    )
    assert result_side is None
    assert reason == "BLOCKED_LOBSTER_5M_KC_STATE_UNAVAILABLE"

    def test_short_holding_bearish_blocks_ltf(self):
        """持有空單，大週期仍 BEARISH → 屏蔽小週期平倉訊號（鏡像）"""
        df = _make_df(
            close=0.01400, ema15=0.01420, ema15_prev=0.01430,
            ema40=0.01460, ema40_prev=0.01462,
        )
        should_block, reason = is_htf_holding_lock_active("SHORT", df)
        assert should_block, f"期望空頭趨勢下屏蔽平空訊號，實得: {reason}"
        assert "阻擋平空" in reason

    def test_long_holding_chop_allows_exit(self):
        """持有多單，大週期走平 CHOP → 允許平倉（趨勢結束）
        
        需確保 spread_ratio < 0.03%（MIN_DIVERGE_RATIO），
        故設 ema15 = ema40 完全相等觸發真正 CHOP。
        """
        df = _make_df(
            close=0.01450, ema15=0.01450000, ema15_prev=0.01450,
            ema40=0.01450000, ema40_prev=0.01450,  # 完全相等 → CHOP
        )
        should_block, reason = is_htf_holding_lock_active("LONG", df)
        assert not should_block, f"期望 CHOP 狀態允許平倉，實得屏蔽: {reason}"

    def test_short_holding_bullish_allows_exit(self):
        """持有空單，大週期轉多 BULLISH → 允許平倉（鏡像：持多在 BEARISH 時也允許平倉）"""
        df = _make_df(
            close=0.01500, ema15=0.01490, ema15_prev=0.01480,
            ema40=0.01450, ema40_prev=0.01448,
        )
        should_block, reason = is_htf_holding_lock_active("SHORT", df)
        assert not should_block, f"期望多頭趨勢下允許平空，實得屏蔽: {reason}"


# ──────────────────────────────────────────────────────────────────────────────
# 5. 邊界值與異常處理
# ──────────────────────────────────────────────────────────────────────────────

class TestEdgeCases:

    def test_missing_ema40_falls_back_to_kc(self):
        """無 EMA40 資料時降級用 KC 中軌判斷，不崩潰"""
        df = pd.DataFrame([
            {"close": 0.01490, "ma15": 0.01480, "kc_middle": 0.01475, "kc_upper": 0.01520, "kc_lower": 0.01430, "atr": 0.0003},
            {"close": 0.01500, "ma15": 0.01490, "kc_middle": 0.01480, "kc_upper": 0.01525, "kc_lower": 0.01435, "atr": 0.0003},
        ])
        # ema40 欄位不存在
        state, reason, details = classify_htf_three_state(df)
        assert state in ("BULLISH", "BEARISH", "CHOP", "UNKNOWN"), f"不應崩潰: {reason}"

    def test_empty_dataframe(self):
        """空 DataFrame 不崩潰"""
        import pandas as pd
        df = pd.DataFrame()
        state, reason, details = classify_htf_three_state(df)
        assert state == "UNKNOWN"

    def test_invalid_side_blocked(self):
        """無效的 side 參數"""
        df = _make_df(
            close=0.01500, ema15=0.01490, ema15_prev=0.01480,
            ema40=0.01450, ema40_prev=0.01448,
        )
        allowed, reason, _ = evaluate_htf_regime_entry_gate("INVALID_SIDE", df)
        assert not allowed


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
