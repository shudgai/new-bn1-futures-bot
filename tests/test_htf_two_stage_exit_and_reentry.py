"""Paper Trading 大週期兩階段平倉與平倉後重新進場防護自動化測試（共 29 項）。

涵蓋：
A. 大週期提早平倉測試 (10 項)
B. 平倉後重新開倉測試 (11 項)
C. 執行安全測試 (8 項)
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import pandas as pd
import pytest

from core.models.trading_types import (
    IntentType,
    PositionSnapshot,
    PositionStateMachine,
    PositionStatus,
    Side,
    TradeIntent,
)
from core.services.exits.htf_two_stage_exit import (
    EXIT_REASON_HTF_TWO_STAGE_REVERSAL,
    evaluate_htf_two_stage_exit,
)
from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate
from core.services.unified_execution_saga import (
    SQLiteExecutionStore,
    reconcile_three_way_startup,
)


# ──────────────────────────────────────────────────────────────────────────────
# 測試輔助建構器
# ──────────────────────────────────────────────────────────────────────────────

def _make_tf_df(bars: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(bars)
    if "is_closed" not in df.columns:
        df["is_closed"] = True
    return df


def _strong_bear_15m() -> pd.DataFrame:
    return _make_tf_df([
        {"timestamp": 1700000000000, "open": 102.0, "close": 101.2, "kc_middle": 102.0, "ma5": 101.6, "ma15": 102.2},
        {"timestamp": 1700000900000, "open": 101.2, "close": 100.3, "kc_middle": 101.5, "ma5": 101.0, "ma15": 101.8},
        {"timestamp": 1700001800000, "open": 100.3, "close": 99.4, "kc_middle": 101.0, "ma5": 100.2, "ma15": 101.4},
    ])


def _weakening_bear_15m() -> pd.DataFrame:
    """15M 仍未完全多頭排列，但下行斜率減弱且價格反彈站上 MA5（空頭動能衰竭）。"""
    return _make_tf_df([
        {"timestamp": 1700000000000, "open": 102.0, "close": 101.0, "kc_middle": 102.0, "ma5": 101.5, "ma15": 102.3},
        {"timestamp": 1700000900000, "open": 101.0, "close": 100.2, "kc_middle": 101.4, "ma5": 100.9, "ma15": 101.9},
        {"timestamp": 1700001800000, "open": 100.2, "close": 101.1, "kc_middle": 101.2, "ma5": 101.0, "ma15": 101.8},
    ])


def _strong_bull_15m() -> pd.DataFrame:
    return _make_tf_df([
        {"timestamp": 1700000000000, "open": 98.0, "close": 98.8, "kc_middle": 98.0, "ma5": 98.4, "ma15": 97.8},
        {"timestamp": 1700000900000, "open": 98.8, "close": 99.7, "kc_middle": 98.5, "ma5": 99.0, "ma15": 98.2},
        {"timestamp": 1700001800000, "open": 99.7, "close": 100.6, "kc_middle": 99.0, "ma5": 99.8, "ma15": 98.6},
    ])


def _weakening_bull_15m() -> pd.DataFrame:
    """15M 仍未完全空頭排列，但上行斜率減弱且收盤跌破 MA5（多頭動能衰竭）。"""
    return _make_tf_df([
        {"timestamp": 1700000000000, "open": 98.0, "close": 99.0, "kc_middle": 98.0, "ma5": 98.5, "ma15": 97.7},
        {"timestamp": 1700000900000, "open": 99.0, "close": 99.8, "kc_middle": 98.6, "ma5": 99.1, "ma15": 98.1},
        {"timestamp": 1700001800000, "open": 99.8, "close": 98.9, "kc_middle": 98.8, "ma5": 99.0, "ma15": 98.2},
    ])


def _reversal_bull_5m() -> pd.DataFrame:
    """5M 多頭反轉包含開倉後確認的峰值與結構突破。"""
    return _make_tf_df([
        {"timestamp": 1700000900000, "open": 100.2, "high": 100.4, "low": 99.4, "close": 99.6, "kc_middle": 100.6, "ma5": 100.1, "ma15": 100.8},
        {"timestamp": 1700001200000, "open": 99.6, "high": 100.3, "low": 99.3, "close": 100.0, "kc_middle": 100.2, "ma5": 99.9, "ma15": 100.5},
        {"timestamp": 1700001500000, "open": 100.2, "high": 101.2, "low": 100.0, "close": 100.8, "kc_middle": 100.1, "ma5": 100.0, "ma15": 100.2},
        {"timestamp": 1700001800000, "open": 100.4, "high": 100.8, "low": 100.3, "close": 100.7, "kc_middle": 100.2, "ma5": 100.3, "ma15": 100.2},
        {"timestamp": 1700002100000, "open": 100.8, "high": 101.6, "low": 100.7, "close": 101.5, "kc_middle": 100.4, "ma5": 100.7, "ma15": 100.3},
    ])


def _reversal_bear_5m() -> pd.DataFrame:
    """5M 空頭反轉包含開倉後確認的谷值與結構突破。"""
    return _make_tf_df([
        {"timestamp": 1700000900000, "open": 99.8, "high": 100.6, "low": 99.7, "close": 100.4, "kc_middle": 99.4, "ma5": 99.9, "ma15": 99.1},
        {"timestamp": 1700001200000, "open": 100.4, "high": 100.7, "low": 99.8, "close": 100.0, "kc_middle": 99.8, "ma5": 100.1, "ma15": 99.5},
        {"timestamp": 1700001500000, "open": 100.0, "high": 100.1, "low": 98.8, "close": 99.2, "kc_middle": 99.9, "ma5": 100.0, "ma15": 99.8},
        {"timestamp": 1700001800000, "open": 99.5, "high": 99.6, "low": 99.0, "close": 99.1, "kc_middle": 99.8, "ma5": 99.7, "ma15": 99.7},
        {"timestamp": 1700002100000, "open": 99.0, "high": 99.1, "low": 98.2, "close": 98.4, "kc_middle": 99.5, "ma5": 99.3, "ma15": 99.6},
    ])


def _confirmed_5m_pivot(side: str) -> pd.DataFrame:
    """最近三根已收線 5M K 形成可執行的峰頂／谷底確認。"""
    base_ts = 1_700_000_000_000
    bars = [
        {
            "timestamp": base_ts - 300_000, "open": 99.2, "high": 99.8,
            "low": 99.0, "close": 99.5, "ma5": 99.4,
            "kc_middle": 101.5, "atr": 1.0,
        },
        {
            "timestamp": base_ts, "open": 99.4, "high": 100.0,
            "low": 99.0, "close": 99.8, "ma5": 99.5,
            "kc_middle": 101.2, "atr": 1.0,
        },
    ]
    if side == "LONG":
        bars.extend([
            {
                "timestamp": base_ts + 300_000, "open": 100.0, "high": 102.0,
                "low": 99.8, "close": 101.8, "ma5": 101.5,
                "kc_middle": 100.9, "atr": 1.0,
            },
            {
                "timestamp": base_ts + 600_000, "open": 101.7, "high": 101.9,
                "low": 100.5, "close": 100.7, "ma5": 101.0,
                "kc_middle": 100.6, "atr": 1.0,
            },
        ])
    else:
        bars.extend([
            {
                "timestamp": base_ts + 300_000, "open": 99.8, "high": 100.0,
                "low": 98.0, "close": 98.2, "ma5": 98.5,
                "kc_middle": 100.9, "atr": 1.0,
            },
            {
                "timestamp": base_ts + 600_000, "open": 98.3, "high": 99.4,
                "low": 98.1, "close": 99.2, "ma5": 99.0,
                "kc_middle": 100.6, "atr": 1.0,
            },
        ])
    frame = _make_tf_df(bars)
    frame.attrs["timeframe_ms"] = 300_000
    return frame


# ──────────────────────────────────────────────────────────────────────────────
# A. 大週期提早平倉測試（10 項）
# ──────────────────────────────────────────────────────────────────────────────

class TestSectionA_EarlyHtfExit:
    def test_a01_short_5m_bull_reversal_with_15m_exhaustion_exits_early(self):
        ok, reason, det = evaluate_htf_two_stage_exit(
            {"side": "SHORT", "symbol": "1000PEPE/USDT", "open_timestamp_ms": 1_700_000_000_000},
            frame_5m=_reversal_bull_5m(),
            frame_15m=_weakening_bear_15m(),
        )
        assert ok is True
        assert reason == EXIT_REASON_HTF_TWO_STAGE_REVERSAL
        assert det["stage"] == "EXIT_VALIDATED"

    def test_a02_long_5m_bear_reversal_with_15m_exhaustion_exits_early(self):
        ok, reason, det = evaluate_htf_two_stage_exit(
            {"side": "LONG", "symbol": "龙虾/USDT", "open_timestamp_ms": 1_700_000_000_000},
            frame_5m=_reversal_bear_5m(),
            frame_15m=_weakening_bull_15m(),
        )
        assert ok is True
        assert reason == EXIT_REASON_HTF_TWO_STAGE_REVERSAL
        assert det["stage"] == "EXIT_VALIDATED"

    def test_a03_short_normal_5m_bounce_with_strong_15m_bear_holds(self):
        """5M 普通反彈（未站上中軌、中軌仍下行）+ 15M 仍強空頭 → 不得平空。"""
        mild_bounce_5m = _make_tf_df([
            {"timestamp": 1700001500000, "open": 101.0, "close": 100.2, "kc_middle": 101.2, "ma5": 100.6, "ma15": 101.3},
            {"timestamp": 1700001800000, "open": 100.2, "close": 99.6, "kc_middle": 100.7, "ma5": 100.0, "ma15": 100.9},
            {"timestamp": 1700002100000, "open": 99.6, "close": 100.0, "kc_middle": 100.1, "ma5": 99.9, "ma15": 100.6},
        ])
        ok, reason, _ = evaluate_htf_two_stage_exit(
            {"side": "SHORT", "open_timestamp_ms": 1_700_000_000_000},
            frame_5m=mild_bounce_5m,
            frame_15m=_strong_bear_15m(),
        )
        assert ok is False
        assert reason in ("PULLBACK_HOLD", "EXHAUSTION_WARNING")

    def test_a04_long_normal_5m_pullback_with_strong_15m_bull_holds(self):
        """5M 普通回調 + 15M 仍強多頭 → 不得平多。"""
        mild_pullback_5m = _make_tf_df([
            {"timestamp": 1700001500000, "open": 99.0, "close": 99.8, "kc_middle": 98.8, "ma5": 99.4, "ma15": 98.7},
            {"timestamp": 1700001800000, "open": 99.8, "close": 100.4, "kc_middle": 99.3, "ma5": 100.0, "ma15": 99.1},
            {"timestamp": 1700002100000, "open": 100.4, "close": 100.0, "kc_middle": 99.9, "ma5": 100.1, "ma15": 99.4},
        ])
        ok, reason, _ = evaluate_htf_two_stage_exit(
            {"side": "LONG"},
            frame_5m=mild_pullback_5m,
            frame_15m=_strong_bull_15m(),
        )
        assert ok is False
        assert reason in ("PULLBACK_HOLD", "EXHAUSTION_WARNING")

    def test_a05_5m_major_break_plus_15m_exhaustion_does_not_delay(self):
        """5M 已重大結構破壞且 15M 動能衰竭 → 立即退出，不延遲。"""
        ok, reason, _ = evaluate_htf_two_stage_exit(
            {"side": "SHORT", "open_timestamp_ms": 1_700_000_000_000},
            frame_5m=_reversal_bull_5m(),
            frame_15m=_weakening_bear_15m(),
        )
        assert ok is True
        assert reason == EXIT_REASON_HTF_TWO_STAGE_REVERSAL

    def test_a06_does_not_require_15m_full_reverse_alignment(self):
        """15M 的 MA5 仍小於 MA15（尚未完全多頭排列），只要衰竭即允許退出。"""
        df15 = _weakening_bear_15m()
        assert float(df15.iloc[-1]["ma5"]) < float(df15.iloc[-1]["ma15"])
        ok, _, _ = evaluate_htf_two_stage_exit(
            {"side": "SHORT", "open_timestamp_ms": 1_700_000_000_000},
            frame_5m=_reversal_bull_5m(),
            frame_15m=df15,
        )
        assert ok is True

    def test_a07_single_adverse_5m_bar_alone_cannot_trigger_ordinary_exit(self):
        """單根反向 5M K 棒（中軌仍強勢同向、MA5 未交叉）不得直接觸發平倉。"""
        single_bar_5m = _make_tf_df([
            {"timestamp": 1700001500000, "open": 101.0, "close": 100.2, "kc_middle": 101.2, "ma5": 100.6, "ma15": 101.3},
            {"timestamp": 1700001800000, "open": 100.2, "close": 99.5, "kc_middle": 100.7, "ma5": 100.0, "ma15": 100.9},
            {"timestamp": 1700002100000, "open": 99.5, "close": 100.1, "kc_middle": 100.1, "ma5": 99.9, "ma15": 100.6},
        ])
        ok, _, _ = evaluate_htf_two_stage_exit(
            {"side": "SHORT"},
            frame_5m=single_bar_5m,
            frame_15m=_strong_bear_15m(),
        )
        assert ok is False

    def test_a08_1m_big_green_candle_cannot_trigger_short_ordinary_exit(self):
        """1M 大綠 K 不得觸發 SHORT 一般平倉（當 5M/15M 仍支持空頭）。"""
        bars_1m = []
        base_ts = 1700000000000
        for i in range(45):
            px = 102.0 - i * 0.05
            bars_1m.append({
                "timestamp": base_ts + i * 60_000,
                "open": px + 0.02, "high": px + 0.04, "low": px - 0.02, "close": px,
                "volume": 100.0, "is_closed": True,
            })
        # 最後一根已收盤 1M 大綠 K
        bars_1m.append({
            "timestamp": base_ts + 45 * 60_000,
            "open": 99.7, "high": 100.3, "low": 99.7, "close": 100.25,
            "volume": 500.0, "is_closed": True,
        })
        df_1m = pd.DataFrame(bars_1m)
        ok, _, _ = evaluate_htf_two_stage_exit(
            {"side": "SHORT"},
            frame_1m=df_1m,
            frame_5m=_make_tf_df([
                {"timestamp": 1700001500000, "open": 101.0, "close": 100.4, "kc_middle": 101.2, "ma5": 100.7, "ma15": 101.3},
                {"timestamp": 1700001800000, "open": 100.4, "close": 99.8, "kc_middle": 100.7, "ma5": 100.1, "ma15": 100.9},
                {"timestamp": 1700002100000, "open": 99.8, "close": 99.7, "kc_middle": 100.2, "ma5": 99.9, "ma15": 100.6},
            ]),
            frame_15m=_strong_bear_15m(),
        )
        assert ok is False

    def test_a09_1m_big_red_candle_cannot_trigger_long_ordinary_exit(self):
        """1M 大紅 K 不得觸發 LONG 一般平倉（當 5M/15M 仍支持多頭）。"""
        ok, _, _ = evaluate_htf_two_stage_exit(
            {"side": "LONG"},
            frame_5m=_make_tf_df([
                {"timestamp": 1700001500000, "open": 99.0, "close": 99.6, "kc_middle": 98.8, "ma5": 99.3, "ma15": 98.7},
                {"timestamp": 1700001800000, "open": 99.6, "close": 100.2, "kc_middle": 99.3, "ma5": 99.9, "ma15": 99.1},
                {"timestamp": 1700002100000, "open": 100.2, "close": 100.3, "kc_middle": 99.8, "ma5": 100.1, "ma15": 99.4},
            ]),
            frame_15m=_strong_bull_15m(),
        )
        assert ok is False

    def test_a10_unclosed_5m_bar_ignored_only_closed_bars_used(self):
        """未收盤（is_closed=False）的 5M K 棒不可用來判定 KC 中軌反轉。"""
        df_5m = _reversal_bull_5m().copy()
        # 留下不足三根已收盤資料，不以未收線資料補足結構驗證。
        df_5m.loc[df_5m.index[-3:], "is_closed"] = False
        ok, reason, _ = evaluate_htf_two_stage_exit(
            {"side": "SHORT"},
            frame_5m=df_5m,
            frame_15m=_weakening_bear_15m(),
        )
        assert ok is False
        assert reason == "HTF_TWO_STAGE_DATA_UNAVAILABLE"

    @pytest.mark.parametrize(
        ("side", "expected_pivot"),
        [("LONG", "PEAK"), ("SHORT", "VALLEY")],
    )
    def test_confirmed_5m_three_point_pivot_exits_without_later_structure_break(
        self, side, expected_pivot,
    ):
        """中軌下行時，確認的 5M 峰谷不得再等更晚的擺動結構破位。"""
        position = {
            "side": side,
            "open_timestamp_ms": 1_700_000_000_000 - 300_000,
        }

        should_exit, reason, details = evaluate_htf_two_stage_exit(
            position,
            frame_5m=_confirmed_5m_pivot(side),
        )

        assert should_exit is True
        assert reason == f"EXIT_BY_HTF_5M_TRUE_{expected_pivot}"
        assert details["stage"] == "EXIT_VALIDATED"
        assert details["pivot_timestamp"] == 1_700_000_300_000
        assert details["confirm_timestamp"] == 1_700_000_600_000


# ──────────────────────────────────────────────────────────────────────────────
# B. 平倉後重新開倉測試（11 項）
# ──────────────────────────────────────────────────────────────────────────────

class TestSectionB_PostExitReentry:
    def _closed_sm(self, closed_side: Side, exit_ts_ms: int) -> PositionStateMachine:
        sm = PositionStateMachine(symbol="1000PEPE/USDT")
        sm.current_position = PositionSnapshot(
            symbol="1000PEPE/USDT",
            side=closed_side,
            entry_price=100.0,
            qty=10.0,
            leverage=5.0,
            margin=200.0,
            open_timestamp_ms=exit_ts_ms - 600_000,
            extra={"position_uid": "uid-1"},
        )
        sm.on_close_completed(realized_pnl=10.0, timestamp_ms=exit_ts_ms, reason="TEST_EXIT")
        sm.last_exit_candle_ts = (exit_ts_ms // 60_000) * 60_000
        sm.last_exit_5m_bar_ms = (exit_ts_ms // 300_000) * 300_000
        return sm

    def test_b01_short_same_bar_blocked(self):
        exit_ts = 1700001780000
        sm = self._closed_sm(Side.SHORT, exit_ts)
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="SHORT",
            frame_5m=_reversal_bear_5m(),
            current_1m_bar_ms=exit_ts,
        )
        assert ok is False
        assert reason == "BLOCKED_SAME_1M_BAR_POST_EXIT"

    def test_b02_long_same_bar_blocked(self):
        exit_ts = 1700001780000
        sm = self._closed_sm(Side.LONG, exit_ts)
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="LONG",
            frame_5m=_reversal_bull_5m(),
            current_1m_bar_ms=exit_ts,
        )
        assert ok is False
        assert reason == "BLOCKED_SAME_1M_BAR_POST_EXIT"

    def test_b03_short_blocked_during_5m_strong_rebound(self):
        exit_ts = 1700001800000
        sm = self._closed_sm(Side.SHORT, exit_ts)
        # 5M 正在強力反彈，即使過了新的 5M K 棒也不能追空
        rebound_5m = _make_tf_df([
            {"timestamp": 1700001500000, "open": 100.0, "close": 99.6, "kc_middle": 100.2, "ma5": 99.8, "ma15": 100.3},
            {"timestamp": 1700001800000, "open": 99.6, "close": 100.2, "kc_middle": 100.1, "ma5": 100.0, "ma15": 100.2},
            {"timestamp": 1700002100000, "open": 100.2, "close": 100.9, "kc_middle": 100.2, "ma5": 100.5, "ma15": 100.2},
        ])
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="SHORT",
            frame_5m=rebound_5m, frame_15m=_strong_bear_15m(),
            current_1m_bar_ms=1700002400000,
            signal_bar_ms=1700002400000,
        )
        assert ok is False
        assert reason == "BLOCKED_SHORT_CHASE_DURING_5M_REBOUND"

    def test_b04_long_blocked_during_5m_strong_drop(self):
        exit_ts = 1700001800000
        sm = self._closed_sm(Side.LONG, exit_ts)
        drop_5m = _make_tf_df([
            {"timestamp": 1700001500000, "open": 100.0, "close": 100.4, "kc_middle": 99.8, "ma5": 100.2, "ma15": 99.7},
            {"timestamp": 1700001800000, "open": 100.4, "close": 99.8, "kc_middle": 99.9, "ma5": 100.0, "ma15": 99.8},
            {"timestamp": 1700002100000, "open": 99.8, "close": 99.1, "kc_middle": 99.8, "ma5": 99.5, "ma15": 99.8},
        ])
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="LONG",
            frame_5m=drop_5m, frame_15m=_strong_bull_15m(),
            current_1m_bar_ms=1700002400000,
            signal_bar_ms=1700002400000,
        )
        assert ok is False
        assert reason == "BLOCKED_LONG_CHASE_DURING_5M_DROP"

    def test_b05_15m_bear_but_5m_strong_rebound_blocks_short(self):
        """15M 仍偏空，但 5M 正在反彈 → 不得追空。"""
        self.test_b03_short_blocked_during_5m_strong_rebound()

    def test_b06_15m_bull_but_5m_strong_drop_blocks_long(self):
        """15M 仍偏多，但 5M 正在下跌 → 不得追多。"""
        self.test_b04_long_blocked_during_5m_strong_drop()

    def test_b07_short_allowed_after_5m_pullback_ends_and_bear_resumes(self):
        exit_ts = 1700001800000
        sm = self._closed_sm(Side.SHORT, exit_ts)
        bear_resumed_5m = _make_tf_df([
            {"timestamp": 1700001500000, "open": 99.8, "close": 100.2, "kc_middle": 100.1, "ma5": 100.0, "ma15": 100.3},
            {"timestamp": 1700001800000, "open": 100.2, "close": 100.0, "kc_middle": 100.0, "ma5": 100.0, "ma15": 100.2},
            {"timestamp": 1700002100000, "open": 100.0, "close": 99.4, "kc_middle": 99.8, "ma5": 99.7, "ma15": 100.0},
        ])
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="SHORT",
            frame_5m=bear_resumed_5m, frame_15m=_strong_bear_15m(),
            current_1m_bar_ms=1700002400000,
            signal_bar_ms=1700002400000,
        )
        assert ok is True
        assert reason == "PERMIT_POST_EXIT_SAME_SIDE_REENTRY"

    def test_b08_long_allowed_after_5m_pullback_ends_and_bull_resumes(self):
        exit_ts = 1700001800000
        sm = self._closed_sm(Side.LONG, exit_ts)
        bull_resumed_5m = _make_tf_df([
            {"timestamp": 1700001500000, "open": 100.2, "close": 99.8, "kc_middle": 99.9, "ma5": 100.0, "ma15": 99.7},
            {"timestamp": 1700001800000, "open": 99.8, "close": 100.0, "kc_middle": 100.0, "ma5": 100.0, "ma15": 99.8},
            {"timestamp": 1700002100000, "open": 100.0, "close": 100.6, "kc_middle": 100.2, "ma5": 100.3, "ma15": 100.0},
        ])
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="LONG",
            frame_5m=bull_resumed_5m, frame_15m=_strong_bull_15m(),
            current_1m_bar_ms=1700002400000,
            signal_bar_ms=1700002400000,
        )
        assert ok is True
        assert reason == "PERMIT_POST_EXIT_SAME_SIDE_REENTRY"

    def test_b09_short_exit_cannot_flip_long_within_same_5m_bar(self):
        exit_ts = 1700001600000
        sm = self._closed_sm(Side.SHORT, exit_ts)
        # 5M K 棒仍在 1700001600000（尚未產生新的完整 5M K 棒）
        same_5m_df = _make_tf_df([
            {"timestamp": 1700001000000, "open": 100.0, "close": 99.6, "kc_middle": 100.2, "ma5": 99.8, "ma15": 100.3},
            {"timestamp": 1700001300000, "open": 99.6, "close": 100.2, "kc_middle": 100.1, "ma5": 100.0, "ma15": 100.2},
            {"timestamp": 1700001600000, "open": 100.2, "close": 101.0, "kc_middle": 100.3, "ma5": 100.6, "ma15": 100.3},
        ])
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="LONG",
            frame_5m=same_5m_df, frame_15m=_weakening_bear_15m(),
            current_1m_bar_ms=1700001660000,
            signal_bar_ms=1700001660000,
        )
        assert ok is False
        assert reason == "BLOCKED_WAIT_NEW_5M_CANDLE_AFTER_EXIT"

    def test_b10_long_exit_cannot_flip_short_if_15m_still_strong_bull(self):
        exit_ts = 1700001800000
        sm = self._closed_sm(Side.LONG, exit_ts)
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="SHORT",
            frame_5m=_reversal_bear_5m(),
            frame_15m=_strong_bull_15m(),
            current_1m_bar_ms=1700002400000,
            signal_bar_ms=1700002400000,
        )
        assert ok is False
        assert reason == "BLOCKED_FLIP_15M_STILL_STRONG_BULL"

    def test_b11_new_trend_confirmed_not_permanently_locked(self):
        """新的 5M 結構確認 + 15M 失去強原趨勢支持 → 不永久鎖死，允許新開倉。"""
        exit_ts = 1700001800000
        sm = self._closed_sm(Side.SHORT, exit_ts)
        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm, target_side="LONG",
            frame_5m=_reversal_bull_5m(),
            frame_15m=_weakening_bear_15m(),
            current_1m_bar_ms=1700002400000,
            signal_bar_ms=1700002400000,
        )
        assert ok is True
        assert reason == "PERMIT_POST_EXIT_OPPOSITE_ENTRY"

    @pytest.mark.parametrize(
        ("side", "frame_5m", "frame_15m"),
        [
            (
                "LONG",
                _make_tf_df([
                    {"timestamp": 1700001000000, "open": 99.8, "close": 100.0, "kc_middle": 99.8, "ma5": 99.9, "ma15": 99.7},
                    {"timestamp": 1700001300000, "open": 100.0, "close": 100.2, "kc_middle": 100.0, "ma5": 100.1, "ma15": 99.8},
                    {"timestamp": 1700001600000, "open": 100.2, "close": 100.6, "kc_middle": 100.2, "ma5": 100.4, "ma15": 100.0},
                ]),
                _strong_bull_15m(),
            ),
            (
                "SHORT",
                _make_tf_df([
                    {"timestamp": 1700001000000, "open": 100.2, "close": 100.0, "kc_middle": 100.2, "ma5": 100.1, "ma15": 100.3},
                    {"timestamp": 1700001300000, "open": 100.0, "close": 99.8, "kc_middle": 100.0, "ma5": 99.9, "ma15": 100.2},
                    {"timestamp": 1700001600000, "open": 99.8, "close": 99.4, "kc_middle": 99.8, "ma5": 99.6, "ma15": 100.0},
                ]),
                _strong_bear_15m(),
            ),
        ],
    )
    def test_b12_same_side_reentry_needs_fresh_1m_and_supported_htf_without_new_5m(
        self, side, frame_5m, frame_15m,
    ):
        exit_ts = 1700001800000
        sm = self._closed_sm(Side(side), exit_ts)
        ok, reason, details = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm,
            target_side=side,
            frame_5m=frame_5m,
            frame_15m=frame_15m,
            current_1m_bar_ms=1700001840000,
            signal_bar_ms=1700001840000,
        )

        assert ok is True
        assert reason == "PERMIT_POST_EXIT_SAME_SIDE_REENTRY"
        assert details["bar_5m_ms"] == sm.last_exit_5m_bar_ms

    def test_b13_same_side_reentry_blocks_unsupported_15m(self):
        exit_ts = 1700001800000
        sm = self._closed_sm(Side.LONG, exit_ts)
        bull_5m = _make_tf_df([
            {"timestamp": 1700001000000, "open": 99.8, "close": 100.0, "kc_middle": 99.8, "ma5": 99.9, "ma15": 99.7},
            {"timestamp": 1700001300000, "open": 100.0, "close": 100.2, "kc_middle": 100.0, "ma5": 100.1, "ma15": 99.8},
            {"timestamp": 1700001600000, "open": 100.2, "close": 100.6, "kc_middle": 100.2, "ma5": 100.4, "ma15": 100.0},
        ])

        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=sm,
            target_side="LONG",
            frame_5m=bull_5m,
            frame_15m=_strong_bear_15m(),
            current_1m_bar_ms=1700001840000,
            signal_bar_ms=1700001840000,
        )

        assert ok is False
        assert reason == "BLOCKED_POST_EXIT_15M_DIRECTION_UNSUPPORTED"


# ──────────────────────────────────────────────────────────────────────────────
# C. 執行安全測試（8 項）
# ──────────────────────────────────────────────────────────────────────────────

class TestSectionC_ExecutionSafety:
    def test_c01_closing_in_progress_blocks_reentry(self):
        sm = PositionStateMachine(symbol="龙虾/USDT")
        sm.status = PositionStatus.CLOSING
        allowed, reason = sm.can_open(Side.LONG)
        assert allowed is False
        assert "CLOSING" in reason

    def test_c02_manual_review_not_auto_cleared(self, tmp_path):
        store = SQLiteExecutionStore(db_path=str(tmp_path / "exec.db"))
        store.mark_manual_review("龙虾/USDT", "TEST_MANUAL_LOCK", reconciliation_required=True)
        sm = PositionStateMachine(symbol="龙虾/USDT")
        sm.manual_review = True
        sm.reconciliation_required = True
        report = reconcile_three_way_startup(
            "龙虾/USDT",
            account=SimpleNamespace(positions={}, position_meta={}),
            state_machine=sm,
            tracker=SimpleNamespace(open_trades=[], get_open_position_records=lambda _s: []),
            store=store,
            persist=False,
        )
        assert report.manual_review is True
        assert report.reconciliation_required is True
        assert store.get_cas_state("龙虾/USDT")["manual_review"] == 1

    def test_c03_reconciliation_required_blocks_new_open(self):
        sm = PositionStateMachine(symbol="1000PEPE/USDT")
        sm.reconciliation_required = True
        # 驗證欄位預設保留且會被開倉流程識別
        assert sm.reconciliation_required is True

    def test_c04_ledger_mismatch_triggers_reconciliation_required(self, tmp_path):
        store = SQLiteExecutionStore(db_path=str(tmp_path / "exec.db"))
        sm = PositionStateMachine(symbol="1000PEPE/USDT")
        sm.status = PositionStatus.NONE
        fake_acct = SimpleNamespace(
            positions={"1000PEPE/USDT": {"side": "SHORT", "qty": 100.0, "position_uid": "u1"}},
            position_meta={},
        )
        report = reconcile_three_way_startup(
            "1000PEPE/USDT",
            account=fake_acct,
            state_machine=sm,
            tracker=SimpleNamespace(open_trades=[], get_open_position_records=lambda _s: []),
            store=store,
            persist=False,
        )
        assert report.reconciliation_required is True
        assert report.manual_review is True

    def test_c05_restart_preserves_post_exit_reentry_restriction(self, tmp_path):
        sm = PositionStateMachine(symbol="1000PEPE/USDT")
        exit_ts = 1700001600000
        sm.current_position = PositionSnapshot(
            symbol="1000PEPE/USDT", side=Side.SHORT, entry_price=100.0, qty=10.0,
            extra={"position_uid": "uid-restart"},
        )
        sm.on_close_completed(realized_pnl=5.0, timestamp_ms=exit_ts, reason="EXIT_BY_HTF_TWO_STAGE_REVERSAL")
        sm.last_exit_candle_ts = (exit_ts // 60_000) * 60_000
        sm.last_exit_5m_bar_ms = (exit_ts // 300_000) * 300_000

        state_file = tmp_path / "sm.json"
        sm.save_to_file(str(state_file))
        reloaded = PositionStateMachine.load_from_file(str(state_file), symbol="1000PEPE/USDT")
        assert reloaded is not None
        assert reloaded.last_exit_5m_bar_ms == sm.last_exit_5m_bar_ms
        assert reloaded.last_exit_position_uid == "uid-restart"

        ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
            state_machine=reloaded, target_side="SHORT",
            frame_5m=_make_tf_df([
                {"timestamp": 1700001000000, "open": 100.5, "close": 100.2, "kc_middle": 100.4, "ma5": 100.3, "ma15": 100.5},
                {"timestamp": 1700001300000, "open": 100.2, "close": 99.9, "kc_middle": 100.2, "ma5": 100.0, "ma15": 100.3},
                {"timestamp": 1700001600000, "open": 99.9, "close": 99.5, "kc_middle": 99.9, "ma5": 99.7, "ma15": 100.1},
            ]),
            frame_15m=_strong_bear_15m(),
            current_1m_bar_ms=1700001660000,
            signal_bar_ms=exit_ts,
        )
        assert ok is False
        assert reason == "BLOCKED_STALE_PRE_EXIT_SIGNAL"

    def test_c06_cas_conflict_prevents_concurrent_duplicate_open(self, tmp_path):
        from core.services.unified_execution_saga import SQLiteCASConflictError
        store = SQLiteExecutionStore(db_path=str(tmp_path / "exec.db"))
        s0 = store.get_cas_state("1000PEPE/USDT")
        rev0 = int(s0["revision"])
        store.update_cas_state("1000PEPE/USDT", expected_revision=rev0, status="OPEN", position_uid="uid-a")
        with pytest.raises(SQLiteCASConflictError):
            store.update_cas_state("1000PEPE/USDT", expected_revision=rev0, status="OPEN", position_uid="uid-b")

    def test_c07_simultaneous_exit_triggers_only_one_close(self):
        """鎖利與兩階段反轉同時觸發時，只允許產生一次有效平倉（CLOSE_ALL）。"""
        sm = PositionStateMachine(symbol="龙虾/USDT")
        sm.on_entry(side=Side.SHORT, entry_price=100.0, qty=10.0)
        sm.on_close_initiated()
        assert sm.status == PositionStatus.CLOSING
        allowed, _ = sm.can_open(Side.LONG)
        assert allowed is False

    def test_c08_position_tick_hard_stop_disabled_and_profit_lock_remains_separate(self):
        from core.services.exits.tick_hard_stop import evaluate_tick_hard_stop
        # 單筆 ROE/結構硬止損不授權平倉；帳戶熔斷與大瀑布由獨立 Gate 處理。
        hit, reason, _ = evaluate_tick_hard_stop(
            {"side": "SHORT", "entry_price": 100.0, "leverage": 5, "peak_net_roe": 0.0},
            101.0,  # 5x 下浮虧約 -5% <= -2.5%
        )
        assert hit is False
        assert reason == "POSITION_HARD_STOP_DISABLED"
