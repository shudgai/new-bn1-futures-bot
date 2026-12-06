"""Binance Futures Bot 2.0: High-Beta Altcoin / Meme Strategy.
Streamlined Midline Breakout Entry & Resilient Wave Holding Architecture.
"""

from __future__ import annotations
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from core.models.trading_types import IntentType, PositionSnapshot, Side, TradeIntent
from core.gates.kc_room_policy import minimum_kc_half_channel_room_ratio
from core.services.exits.staged_profit_lock import evaluate_net_roi_staged_profit_lock

logger = logging.getLogger("strategy.kc_ma_meme")


def _true_pivot_and_midline_turn(
    position: PositionSnapshot | Dict[str, Any],
    frame: pd.DataFrame,
    *,
    midline_only: bool = False,
) -> bool:
    """Require a confirmed pivot or a KC midline reversal with an MA3/MA5 cross."""
    try:
        if isinstance(position, dict):
            position_data = dict(position)
            extra = position_data.get("extra")
            position_side = str(position_data.get("side") or "").upper()
        else:
            position_data = position.to_dict()
            extra = position_data.get("extra")
            position_side = (
                position.side.value if isinstance(position.side, Side)
                else str(position.side).upper()
            )
        position_data["open_timestamp"] = (
            position_data.get("open_timestamp_ms")
            or position_data.get("open_timestamp")
            or (extra.get("open_timestamp") if isinstance(extra, dict) else 0)
        )
        if not midline_only:
            from core.gates.holding_protection_gate import has_confirmed_true_pivot
            has_pivot, _, _ = has_confirmed_true_pivot(
                position_data, frame, float(frame.iloc[-1]["close"]),
            )
            if has_pivot:
                return True

        # 中軌與 MA15 明確轉向平倉：當高點/低點橫盤後才跌破/突破中軌與 MA15 時，
        # 只要 KC 中軌與 MA15 轉向且收盤實體確認跌破/突破雙線，即確認波段反轉。
        if frame is None or len(frame) < 3:
            return False
        curr = frame.iloc[-1]
        prev = frame.iloc[-2]
        prev2 = frame.iloc[-3]
        c_close = float(curr.get("close", 0.0))
        c_kc_mid = float(curr.get("kc_middle", curr.get("kc_mid", 0.0)) or 0.0)
        p_kc_mid = float(prev.get("kc_middle", prev.get("kc_mid", c_kc_mid)) or c_kc_mid)
        p2_kc_mid = float(prev2.get("kc_middle", prev2.get("kc_mid", p_kc_mid)) or p_kc_mid)
        c_ma5 = float(curr.get("ma5", 0.0) or 0.0)
        p_ma5 = float(prev.get("ma5", c_ma5) or c_ma5)
        c_ma3 = float(curr.get("ma3", c_ma5) or c_ma5)
        p_ma3 = float(prev.get("ma3", p_ma5) or p_ma5)
        if min(c_kc_mid, p_kc_mid, p2_kc_mid, c_ma5, p_ma5, c_ma3, p_ma3) <= 0:
            return False

        if position_side == "LONG":
            ma3_ma5_cross_down = p_ma3 >= p_ma5 and c_ma3 < c_ma5
            midline_turning_down = c_kc_mid < p_kc_mid and p_kc_mid >= p2_kc_mid
            return bool(midline_turning_down and ma3_ma5_cross_down and c_close < c_kc_mid)
        if position_side == "SHORT":
            ma3_ma5_cross_up = p_ma3 <= p_ma5 and c_ma3 > c_ma5
            midline_turning_up = c_kc_mid > p_kc_mid and p_kc_mid <= p2_kc_mid
            return bool(midline_turning_up and ma3_ma5_cross_up and c_close > c_kc_mid)
        return False
    except (KeyError, TypeError, ValueError, IndexError, OverflowError):
        return False


def _evaluate_net_roe_lock(position: PositionSnapshot, price: float) -> Optional[str]:
    position_data = position.to_dict()
    extra = position_data.get("extra", {})
    position_data["position_uid"] = (
        extra.get("position_uid")
        or extra.get("position_id")
        or (
            f"{position.symbol}:{position.side.value}:"
            f"{position.open_timestamp_ms}:{position.entry_price}:{position.qty}"
        )
    )
    if position.margin > 0:
        position_data["initial_margin"] = position.margin
    triggered, reason, _ = evaluate_net_roi_staged_profit_lock(
        position_data, price, position.side.value,
    )
    position.extra.update(position_data.get("extra", {}))
    for key in (
        "position_uid", "peak_net_roi", "locked_roi_floor", "current_net_roi",
        "current_net_pnl", "net_roi_profit_lock_state", "net_roi_locked_floor",
    ):
        if key in position_data:
            position.extra[key] = position_data[key]
    return reason if triggered else None


@dataclass
class StrategyConfig:
    """Configurable thresholds for KC, MA, and Meme Wave Trend."""
    kc_ema_period: int = 20
    kc_inner_multiplier: float = 1.5  # 內軌基準
    kc_outer_multiplier: float = 2.5  # 外軌基準
    atr_period: int = 14
    ma_fast_period: int = 5
    ma_slow_period: int = 15
    min_candle_body_atr_ratio: float = 0.35  # 【防橫盤條件1】K 線實體動能門檻 >= 0.35 ATR
    kc_separation_atr_ratio: float = 0.12    # 與 KC 中軌拉開距離 >= 0.12 ATR
    min_ma_spread_atr_ratio: float = 0.15    # 【防橫盤條件2】MA5 與 MA15 最小發散間距 >= 0.15 ATR
    require_ma_diverging: bool = True        # 【防橫盤條件2】均線糾結防呆：要求 abs(MA5 - MA15) 正在擴大
    box_breakout_bars: int = 6               # 【防橫盤條件3】箱體突破確認需突破過去 6 根已收盤 K 線高低點
    max_bars_since_cross: int = 4            # 【防追單條件】距離死叉/金叉超過 4 根 K 線禁止追單 (建議 3~5 根)
    max_bias_from_mid_atr: float = 1.2       # 【防追單條件】價格偏離 KC 中軌超過 1.2 ATR 禁止追單
    band_proximity_atr: float = 0.15         # 【防追單條件】價格距離 KC 外軌小於 0.15 ATR 禁止追單
    chop_max_consecutive_losses: int = 2     # 連虧 2 筆進入防洗冷卻
    chop_cooldown_bars: int = 5              # 【濾網3】防洗冷卻暫停 5 根 K 線
    max_wick_to_body_ratio: float = 0.60   # 反轉長影線大於實體 60% 否決
    max_bias_atr: float = 3.0              # 極端乖離偏離 MA15 超過 3.0 ATR 否決
    extreme_stop_loss_atr: float = 2.0     # 極端反向插針熔斷 2.0 ATR
    initial_protection_bars: int = 5       # 普通 P3 出場保護前 5 根完整 K 線
    hard_stop_loss_pct: float = 0.02       # 進場價反向 2% 硬止損
    hard_stop_loss_atr: float = 3.0        # 3 ATR 硬止損，避免迷因幣正常雜訊觸發過窄止損
    spike_lock_trigger_pct: float = 0.018  # 順向價格移動 1.8% 啟動尖峰鎖利
    spike_lock_trigger_atr: float = 2.0    # 或浮盈達初始 ATR 的 2 倍啟動
    spike_lock_drawdown_pct: float = 0.005 # 峰值回撤進場價的 0.5% 即鎖利
    extreme_reversal_body_atr: float = 1.25
    structural_mid_break_atr: float = 0.25
    structural_mid_slope_atr: float = 0.10
    default_trade_amount_usdt: float = 20.0


@dataclass
class StrategyInput:
    """Encapsulates all real-time market data and indicators for strategy decision-making."""
    symbol: str
    df: Optional[pd.DataFrame] = None
    close: float = 0.0
    live_quote: float = 0.0
    live_bar_open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    open: float = 0.0
    ema20: float = 0.0
    atr: float = 0.0
    ma3: float = 0.0
    prev_ma3: float = 0.0
    ma5: float = 0.0
    ma15: float = 0.0
    prev_ma5: float = 0.0
    prev_ma15: float = 0.0
    oi_change_pct: float = 0.0
    funding_rate: float = 0.0
    consecutive_losses: int = 0
    cooldown_remaining_bars: int = 0
    current_position: Optional[PositionSnapshot] = None
    amount_usdt: Optional[float] = None
    pivot_flip_side: Optional[Side] = None


class KCMaOIStrategy:
    """Binance Futures Bot 2.0 Streamlined Meme Strategy."""

    def __init__(self, config: Optional[StrategyConfig] = None):
        self.config = config or StrategyConfig()
        self._last_decision_context: Dict[str, Any] = {}

    def calculate_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """Enrich OHLCV DataFrame with KC, MA, ATR, and slope indicators."""
        if self.config.kc_ema_period != 20 or self.config.atr_period != 14:
            raise ValueError("KC parameters are fixed at EMA20 / SMA ATR14 / 1.5")
        df = df.copy()
        if len(df) < max(self.config.kc_ema_period, self.config.ma_slow_period) + 2:
            from core.services.technical_indicators import compute_keltner_channels
            kc = compute_keltner_channels(df)
            df["atr"] = kc["atr"]
            df["kc_middle"] = kc["kc_middle"]
            df["kc_upper"] = kc["kc_upper"]
            df["kc_lower"] = kc["kc_lower"]
            return df

        # 1. 均線計算 (MA3, MA5, MA15)
        df["ma3"] = df["close"].rolling(window=3).mean()
        df["ma3_slope"] = df["ma3"].diff()
        df["ma5"] = df["close"].rolling(window=self.config.ma_fast_period).mean()
        df["ma15"] = df["close"].rolling(window=self.config.ma_slow_period).mean()
        df["ma5_slope"] = df["ma5"].diff()

        from core.services.technical_indicators import compute_keltner_channels

        kc = compute_keltner_channels(df)
        df["atr"] = kc["atr"]
        df["kc_middle"] = kc["kc_middle"]
        df["kc_middle_slope"] = df["kc_middle"].diff()
        df["kc_upper_inner"] = df["kc_middle"] + self.config.kc_inner_multiplier * df["atr"]
        df["kc_lower_inner"] = df["kc_middle"] - self.config.kc_inner_multiplier * df["atr"]
        df["kc_upper_outer"] = df["kc_middle"] + self.config.kc_outer_multiplier * df["atr"]
        df["kc_lower_outer"] = df["kc_middle"] - self.config.kc_outer_multiplier * df["atr"]
        df["kc_upper"] = kc["kc_upper"]
        df["kc_lower"] = kc["kc_lower"]
        df["kc_mid"] = df["kc_middle"]

        return df

    def _bounded_stop_loss_price(
        self,
        side: Side,
        price: float,
        atr: float,
        kc_mid: Optional[float] = None,
    ) -> float:
        """Compute stop-loss price bounded to [min_sl_pct, hard_stop_loss_pct].

        Prevents ultra-low-ATR chop (e.g. 0.27%) from triggering premature stop-outs
        while capping high-ATR stops at hard_stop_loss_pct (default 2%) to avoid
        oversized single-trade drawdowns.
        """
        max_sl_pct = max(0.005, float(self.config.hard_stop_loss_pct))
        min_sl_pct = min(0.008, max_sl_pct)
        raw_dist = 3.0 * atr if atr > 0 else price * min_sl_pct
        bounded_dist = min(price * max_sl_pct, max(raw_dist, price * min_sl_pct))
        if side == Side.LONG:
            sl = price - bounded_dist
            if kc_mid is not None and kc_mid > 0:
                sl = min(kc_mid, sl)
            return max(price * (1.0 - max_sl_pct), sl)
        sl = price + bounded_dist
        if kc_mid is not None and kc_mid > 0:
            sl = max(kc_mid, sl)
        return min(price * (1.0 + max_sl_pct), sl)

    def _create_decision_json(
        self,
        action: str,
        confidence: float,
        kc_pos_ratio: float,
        reason: str,
        *,
        is_waterfall_or_surge: bool = False,
        is_wick_washout_delay: bool = False,
        price_vs_dual_lines: str = "BETWEEN",
        ma5_slope: Optional[str] = None,
        kc_mid_slope: Optional[str] = None,
        ma15_slope: Optional[str] = None,
        position_side: Optional[str] = None,
        entry_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """格式化輸出專案標準 JSON 決策結果。"""
        ctx = getattr(self, "_last_decision_context", {})
        pos_ratio_pct = f"{max(0.0, min(100.0, kc_pos_ratio * 100.0)):.1f}%"
        regime = "CONSOLIDATION" if ctx.get("kc_mid_slope") == "FLAT" else ("UPTREND" if ctx.get("kc_mid_slope") == "UP" else "DOWNTREND")
        decision = {
            "symbol": "龙虾/USDT",
            "action": str(action),
            "regime": regime,
            "re_entry_triggered": False,
            "re_entry_count_in_wave": 0,
            "take_profit_reason": "NONE",
            "confidence": round(float(confidence), 2),
            "kc_position_ratio": pos_ratio_pct,
            "is_waterfall_or_surge": bool(is_waterfall_or_surge),
            "is_wick_washout_delay": bool(is_wick_washout_delay),
            "price_vs_dual_lines": str(price_vs_dual_lines),
            "ma5_slope": str(ma5_slope if ma5_slope is not None else ctx.get("ma5_slope", "FLAT")),
            "kc_mid_slope": str(kc_mid_slope if kc_mid_slope is not None else ctx.get("kc_mid_slope", "FLAT")),
            "ma15_slope": str(ma15_slope if ma15_slope is not None else ctx.get("ma15_slope", "FLAT")),
            "position_side": str(position_side if position_side is not None else ctx.get("position_side", "NONE")),
            "entry_price": float(entry_price if entry_price is not None else ctx.get("entry_price", 0.0)),
            "reason": str(reason),
        }
        logger.info("📊 [DECISION_JSON] %s", json.dumps(decision, ensure_ascii=False))
        return decision

    @staticmethod
    def is_valid_candle(
        row: Any,
        atr: float,
        expected_color: Optional[str] = None,
    ) -> bool:
        """過濾純影線或無實體十字星 (Doji)。

        定義有效實體 K 線 (Valid Candle Body)：
        - body = abs(close - open)
        - total_range = high - low
        - 有效 K 線必須同時滿足：
          1. body >= max(0.25 * atr, 0.35 * total_range) （若 atr <= 0 則退化為 0.35 * total_range）
          2. 若指定 expected_color:
             - "GREEN": close > open
             - "RED": close < open
        - 凡不符合者一律視為無效十字星/中性線。
        """
        try:
            c = float(row.get("close", 0.0) if hasattr(row, "get") else getattr(row, "close", 0.0))
            o = float(row.get("open", c) if hasattr(row, "get") else getattr(row, "open", c))
            h = float(row.get("high", max(c, o)) if hasattr(row, "get") else getattr(row, "high", max(c, o)))
            l = float(row.get("low", min(c, o)) if hasattr(row, "get") else getattr(row, "low", min(c, o)))
            body = abs(c - o)
            total_range = max(0.0, h - l)

            min_body = 0.35 * total_range
            if atr > 0:
                min_body = max(0.25 * atr, min_body)

            if body < min_body or body <= 1e-12:
                return False

            if expected_color == "GREEN" and c <= o:
                return False
            if expected_color == "RED" and c >= o:
                return False

            return True
        except (TypeError, ValueError, AttributeError):
            return False

    @staticmethod
    def _evaluate_drift_and_wick_delay(
        side: Side,
        df: pd.DataFrame,
        entry_price: float,
        price: float,
        candle_body: float,
        upper_wick: float,
        lower_wick: float,
        kc_upper: float,
        kc_lower: float,
        kc_mid: float,
        prev_kc_mid: float,
        ma5: float,
        ma15: float,
        prev_ma15: float,
    ) -> tuple[bool, bool, str]:
        """Evaluate non-consecutive drift exit (4-bar >=2 dual-line breaks) and wick washout delay."""
        is_long = side == Side.LONG
        # Washout wick exemption: long adverse wick that closes back inside the outer KC rail
        if is_long:
            wick_delay = (
                candle_body > 0
                and lower_wick > 1.5 * candle_body
                and price > kc_lower
            )
            dual_turning = (kc_mid <= prev_kc_mid) and (ma15 <= prev_ma15)
            below_both = (price < kc_mid) and (price < ma15)
            in_loss = entry_price > 0 and price < entry_price
        else:
            wick_delay = (
                candle_body > 0
                and upper_wick > 1.5 * candle_body
                and price < kc_upper
            )
            dual_turning = (kc_mid >= prev_kc_mid) and (ma15 >= prev_ma15)
            below_both = (price > kc_mid) and (price > ma15)
            in_loss = entry_price > 0 and price > entry_price

        if wick_delay:
            return False, True, "洗盤插針豁免：長影線收回通道內，延後1根K線確認"

        if not dual_turning:
            return False, False, ""

        # Condition 2: broken dual lines + turned into unrealized loss
        # 必須當根為有效順向/實體 K 線，無實體十字星不得觸發破線轉虧離場
        last_row = df.iloc[-1]
        c_atr = float(last_row.get("atr", 0.0) or 0.0)
        curr_is_valid = KCMaOIStrategy.is_valid_candle(last_row, c_atr)
        if below_both and in_loss and curr_is_valid:
            return True, False, (
                "破線轉虧無條件離場：雙防線轉向且跌破開倉均價"
                if is_long else
                "破線轉虧無條件離場：雙防線轉向且漲破開倉均價"
            )

        # Condition 1: >= 2 out of last 4 bars closed across dual lines (allows interleaved small counter bars)
        # 僅計算具備有效實體 (Valid Candle Body) 的 K 棒，無實體十字星 (Doji) 嚴禁計入
        recent4 = df.tail(4)
        if len(recent4) >= 4:
            if is_long:
                break_count = int(sum(
                    1 for _, r in recent4.iterrows()
                    if float(r["close"]) < float(r["kc_middle"])
                    and float(r["close"]) < float(r["ma15"])
                    and KCMaOIStrategy.is_valid_candle(r, float(r.get("atr", c_atr) or c_atr), expected_color="RED")
                ))
                not_reclaimed = price <= ma5
                if break_count >= 2 and not_reclaimed:
                    return True, False, f"趨勢反轉＋重心下移平多：近4根有{break_count}根有效實體紅K收破雙防線且未站回MA5"
            else:
                break_count = int(sum(
                    1 for _, r in recent4.iterrows()
                    if float(r["close"]) > float(r["kc_middle"])
                    and float(r["close"]) > float(r["ma15"])
                    and KCMaOIStrategy.is_valid_candle(r, float(r.get("atr", c_atr) or c_atr), expected_color="GREEN")
                ))
                not_reclaimed = price >= ma5
                if break_count >= 2 and not_reclaimed:
                    return True, False, f"趨勢反轉＋重心上移平空：近4根有{break_count}根有效實體綠K收破雙防線且未跌破MA5"

        return False, False, ""

    def evaluate(
        self,
        symbol: Optional[Any] = None,
        df: Optional[pd.DataFrame] = None,
        current_position: Optional[PositionSnapshot] = None,
        oi_change_rate: float = 0.0,
        funding_rate: float = 0.0,
        amount_usdt: Optional[float] = None,
        strategy_input: Optional[StrategyInput] = None,
    ) -> TradeIntent:
        """Evaluate market data and return an actionable TradeIntent."""
        if isinstance(symbol, StrategyInput):
            strategy_input = symbol
            symbol = strategy_input.symbol

        if strategy_input is not None:
            symbol = strategy_input.symbol
            df = strategy_input.df
            current_position = strategy_input.current_position
            oi_change_rate = strategy_input.oi_change_pct
            funding_rate = strategy_input.funding_rate
            amount_usdt = strategy_input.amount_usdt

        sym = str(symbol or "")
        trade_amount = amount_usdt or self.config.default_trade_amount_usdt

        if df is None or len(df) < max(self.config.kc_ema_period, self.config.ma_slow_period) + 2:
            return TradeIntent(intent_type=IntentType.NONE, symbol=sym, reason="INSUFFICIENT_BARS")

        df = self.calculate_indicators(df)
        from core.ai_advisor import _compute_slope_label
        pos_side_str = (
            current_position.side.value
            if current_position is not None and getattr(current_position, "is_active", False)
            else "NONE"
        )
        pos_entry_px = (
            float(getattr(current_position, "entry_price", 0.0) or 0.0)
            if current_position is not None and getattr(current_position, "is_active", False)
            else 0.0
        )
        self._last_decision_context = {
            "ma5_slope": _compute_slope_label(df, ("ma5", "MA5")),
            "kc_mid_slope": _compute_slope_label(df, ("kc_middle", "kc_mid", "KC_MID", "ema20")),
            "ma15_slope": _compute_slope_label(df, ("ma15", "MA15")),
            "position_side": pos_side_str,
            "entry_price": pos_entry_px,
        }
        curr = df.iloc[-1]
        prev = df.iloc[-2]

        price = float(curr["close"])
        live_quote = float(strategy_input.live_quote or 0.0) if strategy_input is not None else 0.0
        if not math.isfinite(live_quote) or live_quote <= 0:
            live_quote = price
        live_bar_open = float(strategy_input.live_bar_open or 0.0) if strategy_input is not None else 0.0
        if not math.isfinite(live_bar_open) or live_bar_open <= 0:
            live_bar_open = price
        open_price = float(curr["open"])
        high_price = float(curr.get("high", price))
        low_price = float(curr.get("low", price))
        atr = float(curr["atr"]) if not math.isnan(curr["atr"]) else 0.0
        ma3 = float(curr["ma3"]) if "ma3" in curr and not math.isnan(curr["ma3"]) else price
        prev_ma3 = float(prev["ma3"]) if "ma3" in prev and not math.isnan(prev["ma3"]) else ma3
        ma5 = float(curr["ma5"])
        prev_ma5 = float(prev["ma5"])
        ma15 = float(curr["ma15"])
        prev_ma15 = float(prev["ma15"])
        ma5_slope = float(curr["ma5_slope"])
        kc_mid = float(curr["kc_middle"])
        prev_kc_mid = float(prev["kc_middle"]) if "kc_middle" in prev else kc_mid
        kc_mid_slope = float(curr["kc_middle_slope"])
        kc_upper_in = float(curr["kc_upper_inner"])
        kc_lower_in = float(curr["kc_lower_inner"])
        kc_upper_out = float(curr["kc_upper_outer"])
        kc_lower_out = float(curr["kc_lower_outer"])
        kc_upper = float(curr["kc_upper"]) if "kc_upper" in curr else kc_upper_in
        kc_lower = float(curr["kc_lower"]) if "kc_lower" in curr else kc_lower_in
        prev_kc_upper = float(prev["kc_upper"]) if "kc_upper" in prev else (float(prev["kc_upper_inner"]) if "kc_upper_inner" in prev else kc_upper)
        prev_kc_lower = float(prev["kc_lower"]) if "kc_lower" in prev else (float(prev["kc_lower_inner"]) if "kc_lower_inner" in prev else kc_lower)

        candle_body = abs(price - open_price)
        upper_wick = high_price - max(open_price, price)
        lower_wick = min(open_price, price) - low_price
        bias_atr = (abs(price - ma15) / atr) if atr > 0 else 0.0

        indicator_meta = {
            "price": price,
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "ma3": ma3,
            "ma5": ma5,
            "prev_ma5": prev_ma5,
            "ma15": ma15,
            "prev_ma15": prev_ma15,
            "ma5_slope": ma5_slope,
            "kc_mid": kc_mid,
            "kc_mid_slope": kc_mid_slope,
            "kc_upper_in": kc_upper_in,
            "kc_lower_in": kc_lower_in,
            "kc_upper_out": kc_upper_out,
            "kc_lower_out": kc_lower_out,
            "atr": atr,
            "bias_atr": bias_atr,
            "upper_wick": upper_wick,
            "lower_wick": lower_wick,
            "candle_body": candle_body,
        }

        # ═════════════════════════════════════════════════════════════════════
        # 【修改四：出場架構重構 —— 抗中間洗盤，完整抱到波段結束】
        # ═════════════════════════════════════════════════════════════════════
        if current_position and current_position.is_active:
            bars_held = max(0, int(getattr(current_position, "bars_held", 0) or 0))
            prev_close = float(prev["close"])
            prev_open = float(prev["open"])
            prev_kc_mid = float(prev["kc_middle"])
            pivot_midline_exit = _true_pivot_and_midline_turn(current_position, df)
            from core.services.paper_dual_trend_policy import is_entry_candle_locked
            entry_candle_locked = is_entry_candle_locked(current_position, df)

            # 記錄是否曾突破 KC 外軌（走完主波段）
            if current_position.side == Side.LONG and high_price >= kc_upper:
                current_position.extra["touched_kc_outer"] = True
            elif current_position.side == Side.SHORT and low_price <= kc_lower:
                current_position.extra["touched_kc_outer"] = True

            # ─────────────────────────────────────────────────────────────────
            # 1. 多單持倉審查
            # ─────────────────────────────────────────────────────────────────
            if current_position.side == Side.LONG:
                qty = float(current_position.qty or 1000.0)
                account_balance = float(current_position.extra.get("account_balance") or getattr(current_position, "account_balance", None) or 150.0)
                if account_balance <= 0:
                    account_balance = 150.0

                # 計算通道半部空間比率
                half_kc_upper = kc_upper - kc_mid
                kc_pos_ratio_long = (kc_upper - price) / half_kc_upper if half_kc_upper > 0 else 0.0
                half_kc_lower = kc_mid - kc_lower
                kc_pos_ratio_short = (price - kc_lower) / half_kc_lower if half_kc_lower > 0 else 0.0

                entry_price = float(current_position.entry_price)
                entry_atr = float(current_position.extra.get("entry_atr") or atr or 0.0)
                exchange_stop = float(getattr(current_position, "stop_loss_price", 0.0) or 0.0)
                bounded_stop = self._bounded_stop_loss_price(Side.LONG, entry_price, entry_atr)
                hard_stop_price = max(bounded_stop, exchange_stop) if exchange_stop > 0 else bounded_stop

                current_loss_pct = (entry_price - live_quote) * qty / account_balance * 100.0 if account_balance > 0 else 0.0
                breach_lower_pct = (kc_lower_in - live_quote) / kc_lower_in * 100.0 if (live_quote < kc_lower_in and kc_lower_in > 0) else 0.0
                candle_swing_pct = (live_bar_open - live_quote) / live_bar_open * 100.0 if live_bar_open > 0 else 0.0
                live_waterfall_body = live_bar_open - live_quote
                kc_width = max(0.0, kc_upper - kc_lower)
                real_drop_ok = (
                    live_bar_open > 0
                    and (
                        (live_waterfall_body / live_bar_open) > 0.004
                        or (kc_width > 0 and live_waterfall_body > 0.5 * kc_width)
                    )
                )
                dual_line_broken = live_quote < kc_mid and live_quote < ma15
                live_waterfall = (
                    atr > 0 and kc_mid > 0 and ma15 > 0
                    and live_waterfall_body > 2.0 * atr
                    and real_drop_ok
                    and dual_line_broken
                    and live_bar_open >= min(kc_mid, ma15)
                    and ma5 < prev_ma5
                )

                # 【P0 絕對優先：持倉時間止損與超時鈍化逃生機制 (Max Holding Time)】
                open_ts_ms = float(getattr(current_position, "open_timestamp_ms", 0.0) or 0.0)
                now_sec = time.time()
                holding_hours = ((now_sec * 1000.0 - open_ts_ms) / 3600000.0) if open_ts_ms > 0 else 0.0
                unrealized_change_pct = (live_quote - entry_price) / entry_price if entry_price > 0 else 0.0

                if holding_hours >= 4.0:
                    timeout_reason = f"FORCE_TIME_EXIT 多單持倉已達 {holding_hours:.1f} 小時，超過4小時上限強制平倉釋放資金"
                    dec = self._create_decision_json("CLOSE_LONG", 0.99, kc_pos_ratio_long, timeout_reason)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol, side=Side.LONG,
                        price=live_quote, close_ratio=1.0, reason=timeout_reason, indicators=indicator_meta,
                    )
                elif holding_hours >= 2.0 and unrealized_change_pct >= 0.0025:
                    stale_tp_reason = f"STALE_PROFIT_EXIT 多單持倉達 {holding_hours:.1f} 小時且微利 ({unrealized_change_pct*100:.2f}%)，微利落袋避險"
                    dec = self._create_decision_json("CLOSE_LONG", 0.95, kc_pos_ratio_long, stale_tp_reason)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol, side=Side.LONG,
                        price=live_quote, close_ratio=1.0, reason=stale_tp_reason, indicators=indicator_meta,
                    )

                # 【P1 最高優先級】硬性止損與急跌插針保護（無條件優先，不被任何大週期阻擋）
                single_candle_mid_drop = (
                    live_bar_open >= kc_mid and live_quote < kc_mid and (live_bar_open - live_quote) >= 0.8 * atr
                ) if atr > 0 else False
                is_p1_breach = (
                    live_waterfall
                    or single_candle_mid_drop
                    or live_quote <= hard_stop_price
                    or current_loss_pct >= 10.0
                )
                if is_p1_breach:
                    reason_msg = (
                        f"EXIT_BY_EXTREME_WATERFALL 即時大瀑布平多 (body={live_waterfall_body:.8f}, ATR={atr:.8f})"
                        if live_waterfall
                        else (
                            f"STOP_LOSS 單根急跌破KC中軌止損平多 (open={live_bar_open:.4f}, quote={live_quote:.4f}, mid={kc_mid:.4f})"
                            if single_candle_mid_drop
                            else f"STOP_LOSS 硬性止損平多 (quote={live_quote:.4f} <= stop={hard_stop_price:.4f}, 浮虧={current_loss_pct:.2f}%)"
                        )
                    )
                    dual_pos = (
                        "BELOW_BOTH" if (live_quote < kc_mid and live_quote < ma15)
                        else ("ABOVE_BOTH" if (live_quote > kc_mid and live_quote > ma15) else "BETWEEN")
                    )
                    dec = self._create_decision_json(
                        "CLOSE_LONG", 0.99, kc_pos_ratio_long, reason_msg,
                        is_waterfall_or_surge=bool(live_waterfall),
                        price_vs_dual_lines=dual_pos,
                    )
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.LONG,
                        price=live_quote,
                        close_ratio=1.0,
                        reason=reason_msg,
                        indicators=indicator_meta,
                    )

                lock_reason = _evaluate_net_roe_lock(current_position, live_quote)
                if lock_reason:
                    indicator_meta["exit_class"] = "PROFIT_LOCK"
                    indicator_meta["decision_json"] = self._create_decision_json(
                        "CLOSE_LONG", 0.99, kc_pos_ratio_long, lock_reason,
                    )
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.LONG, price=live_quote, close_ratio=1.0,
                        reason=lock_reason, indicators=indicator_meta,
                    )
                if entry_candle_locked:
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=symbol, side=Side.LONG,
                        price=live_quote, reason="ENTRY_CANDLE_GENERAL_EXIT_HOLD",
                        indicators=indicator_meta,
                    )
                if pivot_midline_exit:
                    reason_msg = "TRUE_PIVOT_MIDLINE_REVERSAL 真峰頂確認，立即平多並評估反手"
                    indicator_meta["decision_json"] = self._create_decision_json(
                        "CLOSE_LONG", 0.99, kc_pos_ratio_long, reason_msg,
                    )
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.LONG, price=live_quote, close_ratio=1.0,
                        reason=reason_msg, indicators=indicator_meta,
                    )

                # 【明確止盈（見好就收）】短線動能衰竭即出場，不死等大週期
                # 條件：持倉已有實質利潤 (ROE >= 3.0% 或 價格漲幅 >= 0.5 ATR)，只要 1m 均線動能衰竭即平倉
                pos_gain_atr = (live_quote - entry_price) / entry_atr if entry_atr > 0 else 0.0
                pos_gain_pct = (live_quote - entry_price) / entry_price if entry_price > 0 else 0.0
                has_substantive_profit = (pos_gain_atr >= 0.5) or (pos_gain_pct >= 0.006) or (current_loss_pct <= -3.0)
                ma5_momentum_exhausted = (price < ma5 and ma5 <= prev_ma5)
                upper_kc_stagnation = (high_price >= kc_upper and upper_wick >= 0.5 * candle_body and price < high_price)
                if has_substantive_profit and (ma5_momentum_exhausted or upper_kc_stagnation):
                    tp_reason = (
                        "TAKE_PROFIT 見好就收平多 (跌破MA5且MA5走平/下彎，鎖定利潤)"
                        if ma5_momentum_exhausted
                        else "TAKE_PROFIT 見好就收平多 (觸及KC上軌長上影線滯漲，落袋為安)"
                    )
                    dec = self._create_decision_json("CLOSE_LONG", 0.95, kc_pos_ratio_long, tp_reason)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.LONG, price=live_quote, close_ratio=1.0,
                        reason=tp_reason, indicators=indicator_meta,
                    )

                # 【P2 次高優先級】移動鎖利機制（Profit Locking）
                # 當未實現淨利率達到 +5.0% 啟動保底鎖利；之後每上漲 +2.0% 階梯式上移鎖利線，若從最高獲利點回撤達 3.0%，無條件市價平倉落袋
                current_gross = (live_quote - entry_price) * qty
                highest_price = max(
                    float(getattr(current_position, "highest_price", 0.0) or 0.0),
                    float(current_position.extra.get("highest_price", 0.0) or 0.0),
                    high_price if bars_held > 0 else entry_price,
                    live_quote,
                    entry_price,
                )
                current_position.highest_price = highest_price
                current_position.extra["highest_price"] = highest_price

                peak_gross = max(0.0, (highest_price - entry_price) * qty)
                gross_roi_pct = current_gross / account_balance * 100.0
                peak_gross_roi_pct = peak_gross / account_balance * 100.0

                peak_move_pct = max(0.0, (highest_price - entry_price) / entry_price)
                peak_move_atr = (highest_price - entry_price) / entry_atr if entry_atr > 0 else 0.0
                spike_lock_armed = (
                    bars_held < self.config.initial_protection_bars
                    and (
                        peak_move_pct >= self.config.spike_lock_trigger_pct
                        or peak_move_atr >= self.config.spike_lock_trigger_atr
                    )
                )
                if spike_lock_armed:
                    current_position.extra["profit_lock_active"] = True
                    current_position.extra["spike_profit_lock_active"] = True
                    current_position.extra["spike_peak_price"] = highest_price
                    drawdown_pct = (highest_price - live_quote) / entry_price
                    if drawdown_pct >= self.config.spike_lock_drawdown_pct and pivot_midline_exit:
                        reason_msg = (
                            f"TRUE_PIVOT_MIDLINE_REVERSAL PROFIT_LOCK_SPIKE_LONG peak_move={peak_move_pct:.3%}/"
                            f"{peak_move_atr:.2f}ATR drawdown={drawdown_pct:.3%}"
                        )
                        indicator_meta["exit_class"] = "PROFIT_LOCK"
                        indicator_meta["decision_json"] = self._create_decision_json(
                            "CLOSE_LONG", 0.98, kc_pos_ratio_long, reason_msg,
                        )
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                            side=Side.LONG, price=live_quote, close_ratio=1.0,
                            reason=reason_msg, indicators=indicator_meta,
                        )

                if peak_gross_roi_pct >= (5.0 - 1e-7):
                    lock_step = int((peak_gross_roi_pct - 5.0 + 1e-7) // 2.0) + 1
                    locked_roi_pct = round(2.0 + (lock_step - 1) * 2.0, 2)
                    locked_usdt = round(locked_roi_pct * account_balance / 100.0, 2)
                    current_position.extra["profit_lock_active"] = True
                    current_position.extra["locked_roi_pct"] = locked_roi_pct
                    current_position.extra["locked_gross_pnl"] = locked_usdt
                    current_position.extra["profit_lock_step"] = lock_step

                    drawdown_from_peak_pct = peak_gross_roi_pct - gross_roi_pct
                    if (gross_roi_pct <= locked_roi_pct or drawdown_from_peak_pct >= 3.0) and pivot_midline_exit:
                        reason_msg = f"TRUE_PIVOT_MIDLINE_REVERSAL 階梯鎖利平倉 (浮盈跌破第{lock_step}階保底線 +{locked_roi_pct:.2f}%/{locked_usdt:.2f}U 或自峰值回撤達 {drawdown_from_peak_pct:.2f}% >= 3.0%，落袋並反向評估)"
                        dec = self._create_decision_json("CLOSE_LONG", 0.90, kc_pos_ratio_long, reason_msg)
                        indicator_meta["decision_json"] = dec
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.LONG,
                            price=live_quote,
                            close_ratio=1.0,
                            reason=reason_msg,
                            indicators=indicator_meta,
                        )

                # 【防陰跌緩降（紅紅綠）＋下軌洗盤針豁免】
                drift_exit, wick_delay, drift_reason = self._evaluate_drift_and_wick_delay(
                    Side.LONG, df, entry_price, price, candle_body, upper_wick, lower_wick,
                    kc_upper, kc_lower, kc_mid, prev_kc_mid, ma5, ma15, prev_ma15,
                )
                if wick_delay:
                    dec = self._create_decision_json(
                        "HOLD", 0.85, kc_pos_ratio_long, drift_reason,
                        is_wick_washout_delay=True,
                        price_vs_dual_lines="BELOW_BOTH" if (price < kc_mid and price < ma15) else "BETWEEN",
                    )
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=symbol, side=Side.LONG,
                        price=live_quote, reason=drift_reason, indicators=indicator_meta,
                    )
                if drift_exit:
                    dec = self._create_decision_json(
                        "CLOSE_LONG", 0.92, kc_pos_ratio_long, drift_reason,
                        price_vs_dual_lines="BELOW_BOTH" if (price < kc_mid and price < ma15) else "BETWEEN",
                    )
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol, side=Side.LONG,
                        price=live_quote, close_ratio=1.0, reason=drift_reason, indicators=indicator_meta,
                    )

                # 【未達鎖利門檻前（gross_roi_pct < 5.0%）拔除中途保本砍單】：
                # 嚴禁因回踩開倉價或成本線平倉，正常回踩測試進場成本區一律抱單不平！

                # 普通反轉只走 P3；外軌觸碰、影線或 MA3 抖動不得繞過中軌確認。
                if entry_candle_locked:
                    prev_body_low = min(prev_open, prev_close)
                    prev_body_high = max(prev_open, prev_close)
                    extreme_engulf = (
                        price < open_price and open_price >= prev_body_high
                        and price <= prev_body_low and atr > 0
                        and abs(price - open_price) >= self.config.extreme_reversal_body_atr * atr
                    )
                    previous_mid_slope = float(prev.get("kc_middle_slope", 0.0) or 0.0)
                    current_mid_slope = float(curr.get("kc_middle_slope", 0.0) or 0.0)
                    mid_failure = (
                        price < kc_mid - self.config.structural_mid_break_atr * atr
                        and previous_mid_slope > 0
                        and current_mid_slope <= -self.config.structural_mid_slope_atr * atr
                    )
                    if (extreme_engulf or mid_failure) and pivot_midline_exit:
                        reason_msg = "TRUE_PIVOT_MIDLINE_REVERSAL STRUCTURE_FAILURE_EARLY_EXIT_LONG (真峰頂確認且中軌轉空)"
                        indicator_meta["exit_class"] = "STRUCTURE_FAILURE"
                        indicator_meta["decision_json"] = self._create_decision_json(
                            "CLOSE_LONG", 0.96, kc_pos_ratio_long, reason_msg,
                        )
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                            side=Side.LONG, price=price, close_ratio=1.0,
                            reason=reason_msg, indicators=indicator_meta,
                        )
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=sym,
                        reason="ENTRY_CANDLE_GENERAL_EXIT_HOLD",
                        indicators=indicator_meta,
                    )

                # 【P3 常規健康回調保護與波段終點平倉】：
                # (1) 沒跌破中軌嚴禁常規平多（只要 price >= kc_mid，中軌支撐未破，100% 嚴禁平多）
                # (2) 收盤實質跌破中軌與 MA5（Close < KC_mid 且 Close < MA5）
                # (3) KC 上軌明確轉向向下（KC_upper[t] < KC_upper[t-1]）
                # (4) MA5 向下拐頭與實體紅 K（MA5[t] < MA5[t-1] 且 Close < Open）
                lock_reason = _evaluate_net_roe_lock(current_position, live_quote)
                if lock_reason:
                    indicator_meta["exit_class"] = "PROFIT_LOCK"
                    indicator_meta["decision_json"] = self._create_decision_json(
                        "CLOSE_SHORT", 0.99, kc_pos_ratio_short, lock_reason,
                    )
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.SHORT, price=live_quote, close_ratio=1.0,
                        reason=lock_reason, indicators=indicator_meta,
                    )
                if entry_candle_locked:
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=symbol, side=Side.SHORT,
                        price=live_quote, reason="ENTRY_CANDLE_GENERAL_EXIT_HOLD",
                        indicators=indicator_meta,
                    )
                if pivot_midline_exit:
                    reason_msg = "TRUE_PIVOT_MIDLINE_REVERSAL 平多 (真峰頂確認且KC中軌轉下)"
                    dec = self._create_decision_json("CLOSE_LONG", 0.90, kc_pos_ratio_long, reason_msg)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.LONG, price=price, close_ratio=1.0,
                        reason=reason_msg, indicators=indicator_meta,
                    )
                elif price >= kc_mid:
                    reason_msg = "健康回調續抱多單 (收盤未跌破KC中軌支撐，嚴禁被洗出場)"
                    dec = self._create_decision_json("HOLD", 0.85, kc_pos_ratio_long, reason_msg)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_LONG_TREND_ALIGNED", indicators=indicator_meta)
                else:
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=symbol,
                        reason="HOLD_LONG_WAITING_FOR_CONFIRMED_P3_MIDLINE_REVERSAL",
                        indicators=indicator_meta,
                    )

                dec = self._create_decision_json("HOLD", 0.80, kc_pos_ratio_long, "多單持倉中 (結構健康續抱)")
                indicator_meta["decision_json"] = dec
                return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_LONG_TREND_ALIGNED", indicators=indicator_meta)

            # ─────────────────────────────────────────────────────────────────
            # 2. 空單持倉審查
            # ─────────────────────────────────────────────────────────────────
            if current_position.side == Side.SHORT:
                qty = float(current_position.qty or 1000.0)
                account_balance = float(current_position.extra.get("account_balance") or getattr(current_position, "account_balance", None) or 150.0)
                if account_balance <= 0:
                    account_balance = 150.0

                # 計算通道半部空間比率
                half_kc_upper = kc_upper - kc_mid
                kc_pos_ratio_long = (kc_upper - price) / half_kc_upper if half_kc_upper > 0 else 0.0
                half_kc_lower = kc_mid - kc_lower
                kc_pos_ratio_short = (price - kc_lower) / half_kc_lower if half_kc_lower > 0 else 0.0

                entry_price = float(current_position.entry_price)
                entry_atr = float(current_position.extra.get("entry_atr") or atr or 0.0)
                exchange_stop = float(getattr(current_position, "stop_loss_price", 0.0) or 0.0)
                bounded_stop = self._bounded_stop_loss_price(Side.SHORT, entry_price, entry_atr)
                hard_stop_price = min(bounded_stop, exchange_stop) if exchange_stop > 0 else bounded_stop

                current_loss_pct = (live_quote - entry_price) * qty / account_balance * 100.0 if account_balance > 0 else 0.0
                breach_upper_pct = (live_quote - kc_upper_in) / kc_upper_in * 100.0 if (live_quote > kc_upper_in and kc_upper_in > 0) else 0.0
                candle_swing_pct = (live_quote - live_bar_open) / live_bar_open * 100.0 if live_bar_open > 0 else 0.0
                live_waterfall_body = live_quote - live_bar_open
                kc_width = max(0.0, kc_upper - kc_lower)
                real_surge_ok = (
                    live_bar_open > 0
                    and (
                        (live_waterfall_body / live_bar_open) > 0.004
                        or (kc_width > 0 and live_waterfall_body > 0.5 * kc_width)
                    )
                )
                dual_line_broken = live_quote > kc_mid and live_quote > ma15
                live_waterfall = (
                    atr > 0 and kc_mid > 0 and ma15 > 0
                    and live_waterfall_body > 2.0 * atr
                    and real_surge_ok
                    and dual_line_broken
                    and live_bar_open <= max(kc_mid, ma15)
                    and ma5 > prev_ma5
                )

                # 【P0 絕對優先：持倉時間止損與超時鈍化逃生機制 (Max Holding Time)】
                open_ts_ms = float(getattr(current_position, "open_timestamp_ms", 0.0) or 0.0)
                now_sec = time.time()
                holding_hours = ((now_sec * 1000.0 - open_ts_ms) / 3600000.0) if open_ts_ms > 0 else 0.0
                unrealized_change_pct = (entry_price - live_quote) / entry_price if entry_price > 0 else 0.0

                if holding_hours >= 4.0:
                    timeout_reason = f"FORCE_TIME_EXIT 空單持倉已達 {holding_hours:.1f} 小時，超過4小時上限強制平倉釋放資金"
                    dec = self._create_decision_json("CLOSE_SHORT", 0.99, kc_pos_ratio_short, timeout_reason)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol, side=Side.SHORT,
                        price=live_quote, close_ratio=1.0, reason=timeout_reason, indicators=indicator_meta,
                    )
                elif holding_hours >= 2.0 and unrealized_change_pct >= 0.0025:
                    stale_tp_reason = f"STALE_PROFIT_EXIT 空單持倉達 {holding_hours:.1f} 小時且微利 ({unrealized_change_pct*100:.2f}%)，微利落袋避險"
                    dec = self._create_decision_json("CLOSE_SHORT", 0.95, kc_pos_ratio_short, stale_tp_reason)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol, side=Side.SHORT,
                        price=live_quote, close_ratio=1.0, reason=stale_tp_reason, indicators=indicator_meta,
                    )

                # 【P1 最高優先級】硬性止損與急跌插針保護（無條件優先，不被任何大週期阻擋）
                single_candle_mid_surge = (
                    live_bar_open <= kc_mid and live_quote > kc_mid and (live_quote - live_bar_open) >= 0.8 * atr
                ) if atr > 0 else False
                is_p1_breach = (
                    live_waterfall
                    or single_candle_mid_surge
                    or live_quote >= hard_stop_price
                    or current_loss_pct >= 10.0
                )
                if is_p1_breach:
                    reason_msg = (
                        f"EXIT_BY_EXTREME_WATERFALL 即時大瀑布平空 (body={live_waterfall_body:.8f}, ATR={atr:.8f})"
                        if live_waterfall
                        else (
                            f"STOP_LOSS 單根急漲破KC中軌止損平空 (open={live_bar_open:.4f}, quote={live_quote:.4f}, mid={kc_mid:.4f})"
                            if single_candle_mid_surge
                            else f"STOP_LOSS 硬性止損平空 (quote={live_quote:.4f} >= stop={hard_stop_price:.4f}, 浮虧={current_loss_pct:.2f}%)"
                        )
                    )
                    dual_pos = (
                        "ABOVE_BOTH" if (live_quote > kc_mid and live_quote > ma15)
                        else ("BELOW_BOTH" if (live_quote < kc_mid and live_quote < ma15) else "BETWEEN")
                    )
                    dec = self._create_decision_json(
                        "CLOSE_SHORT", 0.99, kc_pos_ratio_short, reason_msg,
                        is_waterfall_or_surge=bool(live_waterfall),
                        price_vs_dual_lines=dual_pos,
                    )
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.SHORT,
                        price=live_quote,
                        close_ratio=1.0,
                        reason=reason_msg,
                        indicators=indicator_meta,
                    )

                if pivot_midline_exit:
                    reason_msg = "TRUE_PIVOT_MIDLINE_REVERSAL 真谷底確認，立即平空並評估反手"
                    indicator_meta["decision_json"] = self._create_decision_json(
                        "CLOSE_SHORT", 0.99, kc_pos_ratio_short, reason_msg,
                    )
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.SHORT, price=live_quote, close_ratio=1.0,
                        reason=reason_msg, indicators=indicator_meta,
                    )

                # 【明確止盈（見好就收）】短線動能衰竭即出場，不死等大週期
                # 條件：持倉已有實質利潤 (ROE >= 3.0% 或 價格跌幅 >= 0.5 ATR)，只要 1m 均線動能衰竭即平倉
                pos_gain_atr = (entry_price - live_quote) / entry_atr if entry_atr > 0 else 0.0
                pos_gain_pct = (entry_price - live_quote) / entry_price if entry_price > 0 else 0.0
                has_substantive_profit = (pos_gain_atr >= 0.5) or (pos_gain_pct >= 0.006) or (current_loss_pct <= -3.0)
                ma5_momentum_exhausted = (price > ma5 and ma5 >= prev_ma5)
                lower_kc_stagnation = (low_price <= kc_lower and lower_wick >= 0.5 * candle_body and price > low_price)
                if has_substantive_profit and (ma5_momentum_exhausted or lower_kc_stagnation):
                    tp_reason = (
                        "TAKE_PROFIT 見好就收平空 (突破MA5且MA5走平/上勾，鎖定利潤)"
                        if ma5_momentum_exhausted
                        else "TAKE_PROFIT 見好就收平空 (觸及KC下軌長下影線止跌，落袋為安)"
                    )
                    dec = self._create_decision_json("CLOSE_SHORT", 0.95, kc_pos_ratio_short, tp_reason)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.SHORT, price=live_quote, close_ratio=1.0,
                        reason=tp_reason, indicators=indicator_meta,
                    )

                # 【P2 次高優先級】移動鎖利機制（Profit Locking）
                # 當未實現淨利率達到 +5.0% 啟動保底鎖利；之後每上漲 +2.0% 階梯式上移鎖利線，若從最高獲利點回撤達 3.0%，無條件市價平倉落袋
                current_gross = (entry_price - live_quote) * qty
                lowest_price = min(
                    float(getattr(current_position, "lowest_price", float("inf")) or float("inf")),
                    float(current_position.extra.get("lowest_price", float("inf")) or float("inf")),
                    low_price if bars_held > 0 else entry_price,
                    live_quote,
                    entry_price,
                )
                current_position.lowest_price = lowest_price
                current_position.extra["lowest_price"] = lowest_price

                peak_gross = max(0.0, (entry_price - lowest_price) * qty)
                gross_roi_pct = current_gross / account_balance * 100.0
                peak_gross_roi_pct = peak_gross / account_balance * 100.0

                peak_move_pct = max(0.0, (entry_price - lowest_price) / entry_price)
                peak_move_atr = (entry_price - lowest_price) / entry_atr if entry_atr > 0 else 0.0
                spike_lock_armed = (
                    bars_held < self.config.initial_protection_bars
                    and (
                        peak_move_pct >= self.config.spike_lock_trigger_pct
                        or peak_move_atr >= self.config.spike_lock_trigger_atr
                    )
                )
                if spike_lock_armed:
                    current_position.extra["profit_lock_active"] = True
                    current_position.extra["spike_profit_lock_active"] = True
                    current_position.extra["spike_peak_price"] = lowest_price
                    drawdown_pct = (live_quote - lowest_price) / entry_price
                    if drawdown_pct >= self.config.spike_lock_drawdown_pct and pivot_midline_exit:
                        reason_msg = (
                            f"TRUE_PIVOT_MIDLINE_REVERSAL PROFIT_LOCK_SPIKE_SHORT peak_move={peak_move_pct:.3%}/"
                            f"{peak_move_atr:.2f}ATR drawdown={drawdown_pct:.3%}"
                        )
                        indicator_meta["exit_class"] = "PROFIT_LOCK"
                        indicator_meta["decision_json"] = self._create_decision_json(
                            "CLOSE_SHORT", 0.98, kc_pos_ratio_short, reason_msg,
                        )
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                            side=Side.SHORT, price=live_quote, close_ratio=1.0,
                            reason=reason_msg, indicators=indicator_meta,
                        )

                if peak_gross_roi_pct >= (5.0 - 1e-7):
                    lock_step = int((peak_gross_roi_pct - 5.0 + 1e-7) // 2.0) + 1
                    locked_roi_pct = round(2.0 + (lock_step - 1) * 2.0, 2)
                    locked_usdt = round(locked_roi_pct * account_balance / 100.0, 2)
                    current_position.extra["profit_lock_active"] = True
                    current_position.extra["locked_roi_pct"] = locked_roi_pct
                    current_position.extra["locked_gross_pnl"] = locked_usdt
                    current_position.extra["profit_lock_step"] = lock_step

                    drawdown_from_peak_pct = peak_gross_roi_pct - gross_roi_pct
                    if (gross_roi_pct <= locked_roi_pct or drawdown_from_peak_pct >= 3.0) and pivot_midline_exit:
                        reason_msg = f"TRUE_PIVOT_MIDLINE_REVERSAL 階梯鎖利平倉 (浮盈跌破第{lock_step}階保底線 +{locked_roi_pct:.2f}%/{locked_usdt:.2f}U 或自峰值回撤達 {drawdown_from_peak_pct:.2f}% >= 3.0%，落袋並反向評估)"
                        dec = self._create_decision_json("CLOSE_SHORT", 0.90, kc_pos_ratio_short, reason_msg)
                        indicator_meta["decision_json"] = dec
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.SHORT,
                            price=live_quote,
                            close_ratio=1.0,
                            reason=reason_msg,
                            indicators=indicator_meta,
                        )

                # 【防陽漲緩升（綠綠紅）＋上軌洗盤針豁免】
                drift_exit, wick_delay, drift_reason = self._evaluate_drift_and_wick_delay(
                    Side.SHORT, df, entry_price, price, candle_body, upper_wick, lower_wick,
                    kc_upper, kc_lower, kc_mid, prev_kc_mid, ma5, ma15, prev_ma15,
                )
                if wick_delay:
                    dec = self._create_decision_json(
                        "HOLD", 0.85, kc_pos_ratio_short, drift_reason,
                        is_wick_washout_delay=True,
                        price_vs_dual_lines="ABOVE_BOTH" if (price > kc_mid and price > ma15) else "BETWEEN",
                    )
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=symbol, side=Side.SHORT,
                        price=live_quote, reason=drift_reason, indicators=indicator_meta,
                    )
                if drift_exit:
                    dec = self._create_decision_json(
                        "CLOSE_SHORT", 0.92, kc_pos_ratio_short, drift_reason,
                        price_vs_dual_lines="ABOVE_BOTH" if (price > kc_mid and price > ma15) else "BETWEEN",
                    )
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol, side=Side.SHORT,
                        price=live_quote, close_ratio=1.0, reason=drift_reason, indicators=indicator_meta,
                    )

                # 【未達鎖利門檻前（gross_roi_pct < 5.0%）拔除中途保本砍單】：
                # 嚴禁因回彈開倉價或成本線平倉，正常回踩測試進場成本區一律抱單不平！

                # 普通反轉只走 P3；外軌觸碰、影線或 MA5 V 型不得繞過中軌確認。
                if entry_candle_locked:
                    prev_body_low = min(prev_open, prev_close)
                    prev_body_high = max(prev_open, prev_close)
                    extreme_engulf = (
                        price > open_price and open_price <= prev_body_low
                        and price >= prev_body_high and atr > 0
                        and abs(price - open_price) >= self.config.extreme_reversal_body_atr * atr
                    )
                    previous_mid_slope = float(prev.get("kc_middle_slope", 0.0) or 0.0)
                    current_mid_slope = float(curr.get("kc_middle_slope", 0.0) or 0.0)
                    mid_failure = (
                        price > kc_mid + self.config.structural_mid_break_atr * atr
                        and previous_mid_slope < 0
                        and current_mid_slope >= self.config.structural_mid_slope_atr * atr
                    )
                    if (extreme_engulf or mid_failure) and pivot_midline_exit:
                        reason_msg = "TRUE_PIVOT_MIDLINE_REVERSAL STRUCTURE_FAILURE_EARLY_EXIT_SHORT (真谷底確認且中軌轉上)"
                        indicator_meta["exit_class"] = "STRUCTURE_FAILURE"
                        indicator_meta["decision_json"] = self._create_decision_json(
                            "CLOSE_SHORT", 0.96, kc_pos_ratio_short, reason_msg,
                        )
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                            side=Side.SHORT, price=price, close_ratio=1.0,
                            reason=reason_msg, indicators=indicator_meta,
                        )
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=sym,
                        reason="ENTRY_CANDLE_GENERAL_EXIT_HOLD",
                        indicators=indicator_meta,
                    )

                # 【P3 常規健康反彈保護與波段終點平倉】：
                # 【P3 常規健康反彈保護與波段終點平倉】：
                # (1) 沒突破中軌嚴禁常規平空（只要 price <= kc_mid，中軌壓力未破，100% 嚴禁平空）
                # (2) 收盤實質突破中軌與 MA5（Close > KC_mid 且 Close > MA5）
                # (3) KC 下軌明確轉向向上（KC_lower[t] > KC_lower[t-1]）
                # (4) MA5 向上拐頭與實體綠 K（MA5[t] > MA5[t-1] 且 Close > Open）
                if pivot_midline_exit:
                    reason_msg = "TRUE_PIVOT_MIDLINE_REVERSAL 平空 (真谷底確認且KC中軌轉上)"
                    dec = self._create_decision_json("CLOSE_SHORT", 0.90, kc_pos_ratio_short, reason_msg)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL, symbol=symbol,
                        side=Side.SHORT, price=price, close_ratio=1.0,
                        reason=reason_msg, indicators=indicator_meta,
                    )
                elif price <= kc_mid:
                    reason_msg = "健康反彈續抱空單 (收盤未突破KC中軌壓力，嚴禁被洗出場)"
                    dec = self._create_decision_json("HOLD", 0.85, kc_pos_ratio_short, reason_msg)
                    indicator_meta["decision_json"] = dec
                    return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_SHORT_TREND_ALIGNED", indicators=indicator_meta)
                else:
                    return TradeIntent(
                        intent_type=IntentType.NONE, symbol=symbol,
                        reason="HOLD_SHORT_WAITING_FOR_CONFIRMED_P3_MIDLINE_REVERSAL",
                        indicators=indicator_meta,
                    )

                dec = self._create_decision_json("HOLD", 0.80, kc_pos_ratio_short, "空單持倉中 (結構健康續抱)")
                indicator_meta["decision_json"] = dec
                return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_SHORT_TREND_ALIGNED", indicators=indicator_meta)

        # ═════════════════════════════════════════════════════════════════════
        # 【情境 B：空手狀態評估進場 —— 嚴格執行進場硬性過濾 Entry Gates】
        # ═════════════════════════════════════════════════════════════════════

        half_kc_upper = kc_upper - kc_mid
        kc_pos_ratio_long = (kc_upper - price) / half_kc_upper if half_kc_upper > 0 else 0.0
        half_kc_lower = kc_mid - kc_lower
        kc_pos_ratio_short = (price - kc_lower) / half_kc_lower if half_kc_lower > 0 else 0.0

        pivot_flip_side = strategy_input.pivot_flip_side if strategy_input else None
        if pivot_flip_side in (Side.LONG, Side.SHORT):
            green = live_quote > live_bar_open and ma5 > prev_ma5 and live_quote > ma5 and (kc_mid >= prev_kc_mid or live_quote > kc_mid)
            red = live_quote < live_bar_open and ma5 < prev_ma5 and live_quote < ma5 and (kc_mid <= prev_kc_mid or live_quote < kc_mid)
            direction_ok = green if pivot_flip_side == Side.LONG else red
            if direction_ok:
                side_name = pivot_flip_side.value
                reason_msg = f"TRUE_PIVOT_FLIP_{side_name} 峰谷確認同向，立即反手"
                sl_price = self._bounded_stop_loss_price(pivot_flip_side, price, atr)
                tp_price = (
                    max(kc_upper_out, price + 1.5 * atr)
                    if pivot_flip_side == Side.LONG
                    else min(kc_lower_out, price - 1.5 * atr)
                ) if atr > 0 else (price * (1.02 if pivot_flip_side == Side.LONG else 0.98))
                intent_type = IntentType.OPEN_LONG if pivot_flip_side == Side.LONG else IntentType.OPEN_SHORT
                indicator_meta["decision_json"] = self._create_decision_json(
                    side_name, 0.99,
                    kc_pos_ratio_long if pivot_flip_side == Side.LONG else kc_pos_ratio_short,
                    reason_msg,
                )
                return TradeIntent(
                    intent_type=intent_type, symbol=symbol, side=pivot_flip_side,
                    price=live_quote, amount_usdt=trade_amount,
                    suggested_sl_price=sl_price, suggested_tp_price=tp_price,
                    reason=reason_msg, indicators=indicator_meta,
                )

        # ─────────────────────────────────────────────────────────────────
        # 【連續 2 根前棒數據】：用於雙根斜率確認（2026-11-22 新增）
        # ─────────────────────────────────────────────────────────────────
        prev2 = df.iloc[-3] if len(df) >= 3 else prev
        prev2_kc_mid = float(prev2.get("kc_middle", prev_kc_mid))
        prev2_kc_upper = float(prev2.get("kc_upper", prev_kc_upper))
        prev2_kc_lower = float(prev2.get("kc_lower", prev_kc_lower))
        prev2_ma5 = float(prev2.get("ma5", prev_ma5))
        prev2_ma15 = float(prev2.get("ma15", prev_ma15))

        # 連續 2 根 MA 發散開口（0.08% 閾值）
        ma_spread_prev = abs(prev_ma5 - prev_ma15) / prev_ma15 if prev_ma15 > 0 else 0.0

        # ─────────────────────────────────────────────────────────────────
        # 【均線交叉時效性計算】：追蹤距離最近一次金叉/死叉發生了幾根 K 線
        # ─────────────────────────────────────────────────────────────────
        bars_since_death_cross = 999
        bars_since_golden_cross = 999
        ma_cross_count_10 = 0
        if len(df) >= 2:
            lookback_len = min(len(df), 30)
            for i in range(1, lookback_len):
                b_curr = df.iloc[-i]
                b_prev = df.iloc[-i - 1]
                m5_c, m15_c = float(b_curr.get("ma5", 0.0)), float(b_curr.get("ma15", 0.0))
                m5_p, m15_p = float(b_prev.get("ma5", 0.0)), float(b_prev.get("ma15", 0.0))
                if bars_since_death_cross == 999 and m5_c <= m15_c and m5_p > m15_p:
                    bars_since_death_cross = i - 1
                if bars_since_golden_cross == 999 and m5_c >= m15_c and m5_p < m15_p:
                    bars_since_golden_cross = i - 1
                if bars_since_death_cross != 999 and bars_since_golden_cross != 999:
                    break

            # 統計最近 10 根 1m K 線內 MA5 與 MA15 交叉次數
            recent_10 = df.iloc[-min(len(df), 10):]
            m5_series = recent_10["ma5"].to_numpy(dtype=float)
            m15_series = recent_10["ma15"].to_numpy(dtype=float)
            diffs_10 = m5_series - m15_series
            signs_10 = np.sign(diffs_10)
            nonzero_10 = signs_10[signs_10 != 0]
            if len(nonzero_10) >= 2:
                ma_cross_count_10 = int(np.count_nonzero(nonzero_10[1:] != nonzero_10[:-1]))

        # 檢查 MA5 是否脫離纏繞、單邊向上或向下發散擴大
        prev_ma15_safe = float(prev["ma15"]) if "ma15" in prev.index and not math.isnan(prev["ma15"]) else ma15
        ma_gap_curr = abs(ma5 - ma15)
        ma_gap_prev = abs(prev_ma5 - prev_ma15_safe)
        min_ma_gap = self.config.min_ma_spread_atr_ratio * atr  # 0.15 * ATR
        ma_spread_pct = ma_gap_curr / ma15 if ma15 > 0 else 0.0

        # 即時開口解鎖（優先權高於歷史交叉計數）：
        just_golden_crossed = (prev_ma5 <= prev_ma15_safe and ma5 > ma15)
        just_death_crossed = (prev_ma5 >= prev_ma15_safe and ma5 < ma15)
        mid_breakout = (
            (just_golden_crossed and price > kc_mid) or
            (just_death_crossed and price < kc_mid)
        )
        ma_spread_unlocked = (ma_spread_pct >= 0.0005) or mid_breakout

        # 盤整鎖定條件：僅當 ma_spread_pct < 0.0005（兩線高度粘合）且最近 10~12 根 K 線內交叉次數 >= 3 次
        is_consolidation_chop = (ma_spread_pct < 0.0005 and ma_cross_count_10 >= 3 and not ma_spread_unlocked)

        # 檢查最近回踩/反彈 KC 中軌記錄
        recent_bars = df.iloc[-4:] if len(df) >= 4 else df
        was_below_or_at_kc_long = any(
            float(r.get("low", float("inf"))) <= (float(r.get("kc_middle", 0.0)) + 0.20 * atr)
            or float(r.get("open", float("inf"))) <= float(r.get("kc_middle", 0.0))
            or float(r.get("close", float("inf"))) <= float(r.get("kc_middle", 0.0))
            for _, r in recent_bars.iterrows()
        )
        was_above_or_at_kc_short = any(
            float(r.get("high", float("-inf"))) >= (float(r.get("kc_middle", 0.0)) - 0.20 * atr)
            or float(r.get("open", float("-inf"))) >= float(r.get("kc_middle", 0.0))
            or float(r.get("close", float("-inf"))) >= float(r.get("kc_middle", 0.0))
            for _, r in recent_bars.iterrows()
        )

        # ═════════════════════════════════════════════════════════════════════
        # 【進場硬性過濾（Entry Gates — 違反任一條即禁止開倉，輸出 HOLD）】
        # ═════════════════════════════════════════════════════════════════════
        # 計算通道半部剩餘空間比例
        half_kc_upper = kc_upper - kc_mid
        kc_pos_ratio_long = (kc_upper - price) / half_kc_upper if half_kc_upper > 0 else 0.0
        half_kc_lower = kc_mid - kc_lower
        kc_pos_ratio_short = (price - kc_lower) / half_kc_lower if half_kc_lower > 0 else 0.0

        # 1. K 線顏色強制同向與有效實體過濾：
        # 凡是無明顯實體之十字星 (Doji) 或純影線 K 線，一律視為無效中性線，禁止開倉
        is_green_k = self.is_valid_candle(curr, atr, expected_color="GREEN")
        is_red_k = self.is_valid_candle(curr, atr, expected_color="RED")

        # 3. 均線動能與交叉時效（防滯後追單）：
        # 多頭動能：MA3 > MA5 > MA15 呈多頭發散，且 MA5 具備明顯向上斜率
        # MA5 上穿 MA15 必須發生在最近 1～3 根 K 線內 (0 <= bars_since_golden_cross <= 3)；若交叉已久且價格遠離中軌，等待回踩 KC 中軌不破再進場
        pullback_mid_held_long = was_below_or_at_kc_long or (low_price <= kc_mid + 0.25 * atr)
        timing_or_pullback_ok_long = (0 <= bars_since_golden_cross <= 3) or (pullback_mid_held_long and price > kc_mid)
        # Enter on the first confirmed outer-turn candle; do not wait for the
        # lagging MA5/MA15 ordering. MA5 must already be turning with price.
        long_momentum_ok = (ma5 > prev_ma5) and (price > ma5)

        # 空頭動能：MA3 < MA5 < MA15 呈空頭發散，且 MA5 具備明顯向下斜率
        # MA5 下穿 MA15 必須發生在最近 1～3 根 K 線內 (0 <= bars_since_death_cross <= 3)；若交叉已久且價格遠離中軌，等待反彈 KC 中軌受阻再進場
        bounce_mid_resisted_short = was_above_or_at_kc_short or (high_price >= kc_mid - 0.25 * atr)
        timing_or_bounce_ok_short = (0 <= bars_since_death_cross <= 3) or (bounce_mid_resisted_short and price < kc_mid)
        short_momentum_ok = (ma5 < prev_ma5) and (price < ma5)

        # 使用共用的「外軌轉折 → MA5/MA15 交叉 → 同向收線」入口檢查。
        from core.gates.ma5_ma15_cross_entry_gate import validate_ma5_ma15_cross_entry
        cross_long_ok, cross_long_reason, cross_long_details = validate_ma5_ma15_cross_entry(
            df, "LONG", price=price, symbol=symbol,
        )
        cross_short_ok, cross_short_reason, cross_short_details = validate_ma5_ma15_cross_entry(
            df, "SHORT", price=price, symbol=symbol,
        )
        non_chop_long_cross = cross_long_ok and not is_consolidation_chop and is_green_k
        non_chop_short_cross = cross_short_ok and not is_consolidation_chop and is_red_k
        long_room_required = max(0.25, float(cross_long_details.get("required_room_ratio", minimum_kc_half_channel_room_ratio(symbol))))
        short_room_required = max(0.25, float(cross_short_details.get("required_room_ratio", minimum_kc_half_channel_room_ratio(symbol))))
        kc_space_ok_long = (
            (price < kc_upper)
            and kc_pos_ratio_long >= long_room_required
        )
        kc_space_ok_short = (
            (price > kc_lower)
            and kc_pos_ratio_short >= short_room_required
        )
        indicator_meta.update({
            "min_kc_room_ratio_long": long_room_required,
            "min_kc_room_ratio_short": short_room_required,
        })

        # 雙根發散與冷卻期檢查
        is_in_cooldown = (getattr(strategy_input, "cooldown_remaining_bars", 0) > 0)
        dual_bar_spread_ok_short = True
        dual_bar_spread_ok_long = True

        # 通道連續 2 根斜率確認
        channel_a_short = (kc_mid < prev_kc_mid) and (prev_kc_mid < prev2_kc_mid)
        channel_b_short = (ma5 < ma15) and (kc_upper < prev_kc_upper) and (prev_kc_upper < prev2_kc_upper)
        channel_a_long = (kc_mid > prev_kc_mid) and (prev_kc_mid > prev2_kc_mid)
        channel_b_long = (ma5 > ma15) and (kc_lower > prev_kc_lower) and (prev_kc_lower > prev2_kc_lower)

        from core.services.candle_data import closed_consolidation_evidence
        chop_evidence = closed_consolidation_evidence(df, 12)
        is_consolidation_chop = (
            is_consolidation_chop
            or chop_evidence is None
            or bool(chop_evidence.get("is_consolidation"))
        )

        # 斜率與均線嚴格排列檢查（盤整區強制禁止開倉）
        ctx_slopes = getattr(self, "_last_decision_context", {})
        ma5_s = str(ctx_slopes.get("ma5_slope") or "FLAT")
        kc_mid_s = str(ctx_slopes.get("kc_mid_slope") or "FLAT")
        ma15_s = str(ctx_slopes.get("ma15_slope") or "FLAT")

        # 開空條件：kc_mid 與 ma15 斜率皆須向下 (DOWN)，且 MA3 < MA5 < MA15 < KC中軌 明確空頭排列
        strict_short_alignment = (
            kc_mid_s == "DOWN"
            and ma15_s == "DOWN"
            and ma5_s == "DOWN"
            and (ma3 < ma5 < ma15 < kc_mid)
        )

        # 開多條件：kc_mid 與 ma15 斜率皆須向上 (UP)，且 MA3 > MA5 > MA15 > KC中軌 明確多頭排列
        strict_long_alignment = (
            kc_mid_s == "UP"
            and ma15_s == "UP"
            and ma5_s == "UP"
            and (ma3 > ma5 > ma15 > kc_mid)
        )

        # ─────────────────────────────────────────────────────────────────
        # 【中軌轉向開倉（Midline Turn Entry）】
        # ─────────────────────────────────────────────────────────────────
        midline_turn_short = (
            not is_in_cooldown
            and strict_short_alignment
            and kc_mid < prev_kc_mid
            and price < kc_mid
            and price < ma15
            and is_red_k
            and (atr <= 0 or candle_body >= 0.25 * atr)
            and ma5 < ma15
            and short_momentum_ok
            and kc_space_ok_short
        )
        midline_turn_long = (
            not is_in_cooldown
            and strict_long_alignment
            and kc_mid > prev_kc_mid
            and price > kc_mid
            and price > ma15
            and is_green_k
            and (atr <= 0 or candle_body >= 0.25 * atr)
            and ma5 > ma15
            and long_momentum_ok
            and kc_space_ok_long
        )

        # ─────────────────────────────────────────────────────────────────
        # 【做空進場條件（OPEN_SHORT）】
        # ─────────────────────────────────────────────────────────────────
        short_allowed = (
            not is_in_cooldown
            and not is_consolidation_chop
            and strict_short_alignment
            and dual_bar_spread_ok_short
            and is_red_k
            and kc_space_ok_short
            and short_momentum_ok
            and cross_short_ok
        ) or (non_chop_short_cross and strict_short_alignment and not is_in_cooldown) or midline_turn_short
        short_reason = (
            "非盤整死亡交叉+實體紅K"
            if non_chop_short_cross and not is_in_cooldown
            else ("中軌轉向下+空頭排列+實體紅K" if midline_turn_short else f"逢頂轉向+MA5死叉MA15+實體紅K+KC下軌剩餘空間{kc_pos_ratio_short * 100:.1f}%")
        )

        # ─────────────────────────────────────────────────────────────────
        # 【做多進場條件（OPEN_LONG）】
        # ─────────────────────────────────────────────────────────────────
        long_allowed = (
            not is_in_cooldown
            and not is_consolidation_chop
            and strict_long_alignment
            and dual_bar_spread_ok_long
            and is_green_k
            and kc_space_ok_long
            and long_momentum_ok
            and cross_long_ok
        ) or (non_chop_long_cross and strict_long_alignment and not is_in_cooldown) or midline_turn_long
        long_reason = (
            "非盤整黃金交叉+實體綠K"
            if non_chop_long_cross and not is_in_cooldown
            else ("中軌轉向上+多頭排列+實體綠K" if midline_turn_long else f"逢谷轉向+MA5金叉MA15+實體綠K+KC上軌剩餘空間{kc_pos_ratio_long * 100:.1f}%")
        )

        indicator_meta.update({
            "short_allowed": short_allowed,
            "long_allowed": long_allowed,
            "is_green_k": is_green_k,
            "is_red_k": is_red_k,
            "kc_space_ok_long": kc_space_ok_long,
            "kc_space_ok_short": kc_space_ok_short,
            "kc_pos_ratio_long": kc_pos_ratio_long,
            "kc_pos_ratio_short": kc_pos_ratio_short,
            "long_momentum_ok": long_momentum_ok,
            "short_momentum_ok": short_momentum_ok,
            "bars_since_golden_cross": bars_since_golden_cross,
            "bars_since_death_cross": bars_since_death_cross,
            "channel_a_short": channel_a_short,
            "channel_b_short": channel_b_short,
            "channel_a_long": channel_a_long,
            "channel_b_long": channel_b_long,
            "is_consolidation_chop": is_consolidation_chop,
            "ma_spread_pct": ma_spread_pct,
            "ma_spread_prev": ma_spread_prev,
            "dual_bar_spread_ok_long": dual_bar_spread_ok_long,
            "dual_bar_spread_ok_short": dual_bar_spread_ok_short,
            "ma_cross_count_10": ma_cross_count_10,
            "cross_long_reason": cross_long_reason,
            "cross_short_reason": cross_short_reason,
            "cross_long_details": cross_long_details,
            "cross_short_details": cross_short_details,
        })

        # ── 做空開倉判定 (OPEN_SHORT) ──
        if short_allowed:
            sl_price = self._bounded_stop_loss_price(Side.SHORT, price, atr, kc_mid=kc_mid)
            tp_price = min(kc_lower_out, price - 1.5 * atr) if atr > 0 else price * 0.98
            dec = self._create_decision_json("SHORT", 0.90, kc_pos_ratio_short, short_reason)
            indicator_meta["decision_json"] = dec
            return TradeIntent(
                intent_type=IntentType.OPEN_SHORT,
                symbol=symbol,
                side=Side.SHORT,
                price=price,
                amount_usdt=trade_amount,
                suggested_sl_price=sl_price,
                suggested_tp_price=tp_price,
                reason=short_reason,
                indicators=indicator_meta,
            )

        # ── 做多開倉判定 (OPEN_LONG) ──
        if long_allowed:
            sl_price = self._bounded_stop_loss_price(Side.LONG, price, atr, kc_mid=kc_mid)
            tp_price = max(kc_upper_out, price + 1.5 * atr) if atr > 0 else price * 1.02
            dec = self._create_decision_json("LONG", 0.90, kc_pos_ratio_long, long_reason)
            indicator_meta["decision_json"] = dec
            return TradeIntent(
                intent_type=IntentType.OPEN_LONG,
                symbol=symbol,
                side=Side.LONG,
                price=price,
                amount_usdt=trade_amount,
                suggested_sl_price=sl_price,
                suggested_tp_price=tp_price,
                reason=long_reason,
                indicators=indicator_meta,
            )

        # ── 空手觀望 (HOLD) 判定與 JSON 輸出 ──
        if is_in_cooldown:
            hold_reason = f"平倉後降溫冷卻中 (剩餘 {strategy_input.cooldown_remaining_bars} 根 K 棒)"
            hold_ratio = kc_pos_ratio_long if price >= kc_mid else kc_pos_ratio_short
        elif price >= kc_mid:
            hold_ratio = kc_pos_ratio_long
            if not is_green_k:
                hold_reason = "位於KC中軌之上但為實體紅K回跌，嚴禁接刀做多 (HOLD)"
            elif not kc_space_ok_long:
                hold_reason = f"KC上半部剩餘空間不足 ({kc_pos_ratio_long * 100:.1f}% < {long_room_required * 100:.0f}%)，等待回抽或空間恢復 (HOLD)"
            elif not long_momentum_ok:
                hold_reason = "MA5尚未向上拐頭並站穩，等待谷底轉向確認 (HOLD)"
            elif not timing_or_pullback_ok_long:
                hold_reason = f"金叉已過{bars_since_golden_cross}根且未回踩中軌，拒絕追高，等待回踩KC中軌 (HOLD)"
            else:
                hold_reason = "未符做多進場硬性條件，保持空手觀望 (HOLD)"
        else:
            hold_ratio = kc_pos_ratio_short
            if not is_red_k:
                hold_reason = "位於KC中軌之下但為實體綠K反彈，嚴禁摸頂開空 (HOLD)"
            elif not kc_space_ok_short:
                hold_reason = f"KC下半部剩餘空間不足 ({kc_pos_ratio_short * 100:.1f}% < {short_room_required * 100:.0f}%)，等待回抽或空間恢復 (HOLD)"
            elif not short_momentum_ok:
                hold_reason = "MA5尚未向下拐頭並壓制價格，等待峰頂轉向確認 (HOLD)"
            elif not timing_or_bounce_ok_short:
                hold_reason = f"死叉已過{bars_since_death_cross}根且未反彈中軌，拒絕殺低，等待反彈KC中軌 (HOLD)"
            else:
                hold_reason = "未符做空進場硬性條件，保持空手觀望 (HOLD)"

        dec = self._create_decision_json("HOLD", 0.80, hold_ratio, hold_reason)
        indicator_meta["decision_json"] = dec
        return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason=hold_reason, indicators=indicator_meta)


# Alias for naming consistency
KCMaOiMemeStrategy = KCMaOIStrategy
