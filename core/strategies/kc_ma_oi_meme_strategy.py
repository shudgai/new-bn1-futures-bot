"""Binance Futures Bot 2.0: High-Beta Altcoin / Meme Strategy.
Streamlined Midline Breakout Entry & Resilient Wave Holding Architecture.
"""

from __future__ import annotations
import math
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import pandas as pd

from core.models.trading_types import IntentType, PositionSnapshot, Side, TradeIntent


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
    chop_max_consecutive_losses: int = 2     # 連虧 2 筆進入防洗冷卻
    chop_cooldown_bars: int = 5              # 【濾網3】防洗冷卻暫停 5 根 K 線
    max_wick_to_body_ratio: float = 0.60   # 反轉長影線大於實體 60% 否決
    max_bias_atr: float = 3.0              # 極端乖離偏離 MA15 超過 3.0 ATR 否決
    extreme_stop_loss_atr: float = 2.0     # 極端反向插針熔斷 2.0 ATR
    initial_protection_bars: int = 10      # 開倉保護期 10 根 K 線
    default_trade_amount_usdt: float = 20.0


@dataclass
class StrategyInput:
    """Encapsulates all real-time market data and indicators for strategy decision-making."""
    symbol: str
    df: Optional[pd.DataFrame] = None
    close: float = 0.0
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


class KCMaOIStrategy:
    """Binance Futures Bot 2.0 Streamlined Meme Strategy."""

    def __init__(self, config: Optional[StrategyConfig] = None):
        self.config = config or StrategyConfig()

    def calculate_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """Enrich OHLCV DataFrame with KC, MA, ATR, and slope indicators."""
        df = df.copy()
        if len(df) < max(self.config.kc_ema_period, self.config.ma_slow_period) + 2:
            return df

        # 1. 均線計算 (MA3, MA5, MA15)
        df["ma3"] = df["close"].rolling(window=3).mean()
        df["ma3_slope"] = df["ma3"].diff()
        df["ma5"] = df["close"].rolling(window=self.config.ma_fast_period).mean()
        df["ma15"] = df["close"].rolling(window=self.config.ma_slow_period).mean()
        df["ma5_slope"] = df["ma5"].diff()

        # 2. ATR 計算
        high_low = df["high"] - df["low"]
        high_close = (df["high"] - df["close"].shift(1)).abs()
        low_close = (df["low"] - df["close"].shift(1)).abs()
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        df["atr"] = tr.rolling(window=self.config.atr_period).mean()

        # 3. 肯特納通道 KC (中軌 EMA20, 內軌 1.5 ATR, 外軌 2.5 ATR)
        df["kc_middle"] = df["close"].ewm(span=self.config.kc_ema_period, adjust=False).mean()
        df["kc_middle_slope"] = df["kc_middle"].diff()
        df["kc_upper_inner"] = df["kc_middle"] + self.config.kc_inner_multiplier * df["atr"]
        df["kc_lower_inner"] = df["kc_middle"] - self.config.kc_inner_multiplier * df["atr"]
        df["kc_upper_outer"] = df["kc_middle"] + self.config.kc_outer_multiplier * df["atr"]
        df["kc_lower_outer"] = df["kc_middle"] - self.config.kc_outer_multiplier * df["atr"]

        return df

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
        curr = df.iloc[-1]
        prev = df.iloc[-2]

        price = float(curr["close"])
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
        kc_mid_slope = float(curr["kc_middle_slope"])
        kc_upper_in = float(curr["kc_upper_inner"])
        kc_lower_in = float(curr["kc_lower_inner"])
        kc_upper_out = float(curr["kc_upper_outer"])
        kc_lower_out = float(curr["kc_lower_outer"])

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
            bars_held = getattr(current_position, "bars_held", 0)
            prev_close = float(prev["close"])
            prev_open = float(prev["open"])
            prev_kc_mid = float(prev["kc_middle"])

            # 記錄是否曾突破 KC 外軌（走完主波段）
            if current_position.side == Side.LONG and high_price >= kc_upper_in:
                current_position.extra["touched_kc_outer"] = True
            elif current_position.side == Side.SHORT and low_price <= kc_lower_in:
                current_position.extra["touched_kc_outer"] = True

            # ─────────────────────────────────────────────────────────────────
            # 1. 多單持倉審查
            # ─────────────────────────────────────────────────────────────────
            if current_position.side == Side.LONG:
                # 出場防護 c1：極端 2.0 * ATR 閃崩熔斷保護（最高優先級市價出場）
                adverse_loss_atr = (current_position.entry_price - price) / atr if atr > 0 else 0.0
                adverse_candle_atr = (open_price - price) / atr if atr > 0 else 0.0
                if (adverse_loss_atr >= self.config.extreme_stop_loss_atr or adverse_candle_atr >= self.config.extreme_stop_loss_atr) and price < kc_mid:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.LONG,
                        price=price,
                        close_ratio=1.0,
                        reason=f"極端2.0ATR閃崩熔斷平倉 (跌幅達 {max(adverse_loss_atr, adverse_candle_atr):.2f} ATR 擊穿中軌)",
                        indicators=indicator_meta,
                    )

                # ─────────────────────────────────────────────────────────────────
                # 出場防護 c2：階梯動態鎖利保護（最高優先級獲利保護，不等 1M 收盤）
                # ─────────────────────────────────────────────────────────────────
                cur_roe = ((price - current_position.entry_price) / current_position.entry_price * current_position.leverage * 100.0) if current_position.entry_price > 0 else 0.0
                highest_roe = max(float(current_position.highest_roe or 0.0), cur_roe)
                current_position.highest_roe = highest_roe

                highest_price = max(
                    float(getattr(current_position, "highest_price", 0.0) or 0.0),
                    float(current_position.extra.get("highest_price", 0.0) or 0.0),
                    high_price,
                    price,
                    current_position.entry_price,
                )
                current_position.highest_price = highest_price
                current_position.extra["highest_price"] = highest_price

                gain_atr = ((price - current_position.entry_price) / atr) if atr > 0 else 0.0
                peak_gain_atr = max(float(current_position.extra.get("peak_gain_atr", 0.0)), gain_atr)
                current_position.extra["peak_gain_atr"] = peak_gain_atr

                # 記錄與標記「已啟動鎖利 (Profit Lock Active)」狀態（達到 +10% ROE 或已有獲利鎖利保護）
                is_profit_lock_active = bool(highest_roe >= 10.0 or peak_gain_atr >= 1.0 or current_position.extra.get("profit_lock_active"))
                if is_profit_lock_active:
                    current_position.extra["profit_lock_active"] = True

                # 【物理 K 線方向防呆硬閘門】：平多單時當前即時 K 線必須為「陰線 (紅 K)」(price < open_price)
                # 若當前 K 線已經翻為「陽線 (綠 K)」(price >= open_price)，代表買盤正在拉升反攻，一票否決平多！
                is_red_candle = price < open_price

                # 【強化動態移動保底線（真正鎖住高點利潤，不等 1M 收盤）】
                # 一旦啟動鎖利，保底鎖利線 (lock_floor_price) 隨波段最高價 (highest_price) 即時動態上移
                # 至少鎖住最高浮動獲利的 70%，或設為 highest_price - 0.6 * ATR
                max_gain = highest_price - current_position.entry_price
                if is_profit_lock_active and max_gain > 0:
                    target_lock_70 = current_position.entry_price + max_gain * 0.70
                    target_lock_atr = highest_price - 0.6 * atr if atr > 0 else target_lock_70
                    lock_floor_price = max(target_lock_70, target_lock_atr)
                    current_position.extra["lock_floor_price"] = lock_floor_price

                    if price < lock_floor_price and is_red_candle:
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.LONG,
                            price=price,
                            close_ratio=1.0,
                            reason=f"動態移動鎖利觸發 (跌破保底線 {lock_floor_price:.6g}，鎖住高點利潤)",
                            indicators=indicator_meta,
                        )

                # 達到 +20% ROE 時鎖定至少 +12%
                if highest_roe >= 20.0 and cur_roe < 12.0 and is_red_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.LONG,
                        price=price,
                        close_ratio=1.0,
                        reason="階梯鎖利觸發 (浮盈自+20%回撤，鎖住 +12% ROE 出場)",
                        indicators=indicator_meta,
                    )
                # 達到 +10% ROE 時鎖定至少 +4%
                if highest_roe >= 10.0 and cur_roe < 4.0 and is_red_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.LONG,
                        price=price,
                        close_ratio=1.0,
                        reason="階梯鎖利觸發 (浮盈自+10%回撤，鎖住保底 +4% ROE 出場)",
                        indicators=indicator_meta,
                    )

                # ─────────────────────────────────────────────────────────────────
                # 出場觸發 a：波段力竭反轉 (WAVE_END) —— 三大硬性一票否決 (VETO_HOLD)
                # ─────────────────────────────────────────────────────────────────
                curr_bear_body = open_price - price
                prev_bull_body = prev_close - prev_open
                has_completed_wave = bool(current_position.extra.get("touched_kc_outer") or high_price >= kc_upper_in)
                is_bear_engulf = (
                    price < open_price
                    and curr_bear_body >= max(prev_bull_body, 0.35 * atr)
                    and price <= prev_open
                    and price < ma5
                    and ma5 < prev_ma5
                )

                # 判定是否有連續 2 根反向實體 K 線收盤站穩 KC 中軌另一側
                two_bars_below_kc = (
                    price < open_price and price < kc_mid
                    and prev_close < prev_open and prev_close < prev_kc_mid
                )

                if has_completed_wave and is_bear_engulf and is_red_candle:
                    # 【否決1：波段中軌順向續抱鐵律】
                    # 僅在「尚未啟動鎖利」的初期持倉階段才受中軌防洗攔截；已啟動鎖利後保護利潤為最高優先級！
                    if not is_profit_lock_active and kc_mid_slope > 0 and price >= kc_mid:
                        pass  # VETO_HOLD
                    # 【否決2：波段未實質展開防洗保護】
                    # ROE < 8% 或最大浮動漲幅 < 1.0 * ATR，波段尚未拉開利潤空間，嚴禁在成本區洗盤出場！
                    elif not is_profit_lock_active and (highest_roe < 8.0 or peak_gain_atr < 1.0):
                        pass  # VETO_HOLD
                    # 【否決3：放寬中軌回踩容忍度】
                    # 即使回踩瞬間微幅刺穿中軌，只要沒有連續 2 根收盤站穩中軌下方且中軌未反向拐頭，一律續抱！
                    elif not is_profit_lock_active and not two_bars_below_kc and kc_mid_slope >= 0:
                        pass  # VETO_HOLD
                    else:
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.LONG,
                            price=price,
                            close_ratio=1.0,
                            reason="波段力竭反轉平倉 (衝破KC外軌後大實體陰線吞沒前棒且跌破MA5)",
                            indicators=indicator_meta,
                        )

                # ─────────────────────────────────────────────────────────────────
                # 出場觸發 b：趨勢正式反轉
                # ─────────────────────────────────────────────────────────────────
                # 連續 2 根反向實體 K 線收盤明確站穩 KC 中軌另一側，且 MA5 反向交叉 MA15
                ma5_dead_cross_ma15 = ma5 < ma15
                if two_bars_below_kc and ma5_dead_cross_ma15 and is_red_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.LONG,
                        price=price,
                        close_ratio=1.0,
                        reason="趨勢正式反轉平多 (連續2根實體陰線收盤跌破KC中軌且MA5跌破MA15)",
                        indicators=indicator_meta,
                    )

                # 【開倉前 10 根 K 線保護期】：允許 KC 中軌慢慢轉平展開；只要無連續 2 根破位，禁止平倉
                if bars_held < self.config.initial_protection_bars:
                    if two_bars_below_kc and is_red_candle:
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.LONG,
                            price=price,
                            close_ratio=1.0,
                            reason="開倉保護期連續2根反向實體跌破KC中軌破位，止損出場",
                            indicators=indicator_meta,
                        )
                    return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_LONG_INITIAL_PROTECTION")

                # 【波段中繼抗洗盤】：持倉期間只要「KC 中軌保持順向」且「無連續 2 根反向實體 K 線收盤站穩 KC 中軌另一側」，中間小回調一律強制續抱！
                # 僅在未啟動鎖利時生效；若已啟動鎖利，走高點保護通道
                if not is_profit_lock_active and kc_mid_slope >= -1e-8 and not two_bars_below_kc:
                    return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_LONG_WAVE_CONTINUATION")

                # 後續若已連續 2 根破位站穩中軌下方，執行止損離場
                if two_bars_below_kc and is_red_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.LONG,
                        price=price,
                        close_ratio=1.0,
                        reason="連續2根反向實體陰線收盤站穩KC中軌下方，破位平多出場",
                        indicators=indicator_meta,
                    )

                # 若中軌斜率實質反轉向下，亦執行平倉離場
                if kc_mid_slope < -1e-8 and is_red_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.LONG,
                        price=price,
                        close_ratio=1.0,
                        reason=f"KC中軌斜率實質反轉向下 ({kc_mid_slope:.6g})，平多出場",
                        indicators=indicator_meta,
                    )

                return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_LONG_TREND_ALIGNED")

            # ─────────────────────────────────────────────────────────────────
            # 2. 空單持倉審查
            # ─────────────────────────────────────────────────────────────────
            if current_position.side == Side.SHORT:
                # 出場防護 c1：極端 2.0 * ATR 閃崩熔斷保護（最高優先級市價出場）
                adverse_loss_atr = (price - current_position.entry_price) / atr if atr > 0 else 0.0
                adverse_candle_atr = (price - open_price) / atr if atr > 0 else 0.0
                if (adverse_loss_atr >= self.config.extreme_stop_loss_atr or adverse_candle_atr >= self.config.extreme_stop_loss_atr) and price > kc_mid:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.SHORT,
                        price=price,
                        close_ratio=1.0,
                        reason=f"極端2.0ATR閃崩熔斷平倉 (漲幅達 {max(adverse_loss_atr, adverse_candle_atr):.2f} ATR 擊穿中軌)",
                        indicators=indicator_meta,
                    )

                # ─────────────────────────────────────────────────────────────────
                # 出場防護 c2：階梯動態鎖利保護（最高優先級獲利保護，不等 1M 收盤）
                # ─────────────────────────────────────────────────────────────────
                cur_roe = ((current_position.entry_price - price) / current_position.entry_price * current_position.leverage * 100.0) if current_position.entry_price > 0 else 0.0
                highest_roe = max(float(current_position.highest_roe or 0.0), cur_roe)
                current_position.highest_roe = highest_roe

                lowest_price = min(
                    float(getattr(current_position, "lowest_price", float("inf")) or float("inf")),
                    float(current_position.extra.get("lowest_price", float("inf")) or float("inf")),
                    low_price,
                    price,
                    current_position.entry_price,
                )
                current_position.lowest_price = lowest_price
                current_position.extra["lowest_price"] = lowest_price

                gain_atr = ((current_position.entry_price - price) / atr) if atr > 0 else 0.0
                peak_gain_atr = max(float(current_position.extra.get("peak_gain_atr", 0.0)), gain_atr)
                current_position.extra["peak_gain_atr"] = peak_gain_atr

                # 記錄與標記「已啟動鎖利 (Profit Lock Active)」狀態（達到 +10% ROE 或已有獲利鎖利保護）
                is_profit_lock_active = bool(highest_roe >= 10.0 or peak_gain_atr >= 1.0 or current_position.extra.get("profit_lock_active"))
                if is_profit_lock_active:
                    current_position.extra["profit_lock_active"] = True

                # 【物理 K 線方向防呆硬閘門】：平空單時當前即時 K 線必須為「陽線 (綠 K)」(price > open_price)
                # 若當前 K 線為「陰線 (紅 K)」(price <= open_price)，代表賣盤正在下殺推波，一票否決平空！
                is_green_candle = price > open_price

                # 【強化動態移動保底線（真正鎖住低點利潤，不等 1M 收盤）】
                # 一旦啟動鎖利，保底鎖利線 (lock_ceiling_price) 隨波段最低價 (lowest_price) 即時動態下移
                # 至少鎖住最高浮動獲利的 70%，或設為 lowest_price + 0.6 * ATR
                max_gain = current_position.entry_price - lowest_price
                if is_profit_lock_active and max_gain > 0:
                    target_lock_70 = current_position.entry_price - max_gain * 0.70
                    target_lock_atr = lowest_price + 0.6 * atr if atr > 0 else target_lock_70
                    lock_ceiling_price = min(target_lock_70, target_lock_atr)
                    current_position.extra["lock_ceiling_price"] = lock_ceiling_price

                    if price > lock_ceiling_price and is_green_candle:
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.SHORT,
                            price=price,
                            close_ratio=1.0,
                            reason=f"動態移動鎖利觸發 (突破保底線 {lock_ceiling_price:.6g}，鎖住低點利潤)",
                            indicators=indicator_meta,
                        )

                # 達到 +20% ROE 時鎖定至少 +12%
                if highest_roe >= 20.0 and cur_roe < 12.0 and is_green_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.SHORT,
                        price=price,
                        close_ratio=1.0,
                        reason="階梯鎖利觸發 (浮盈自+20%反彈，鎖住 +12% ROE 出場)",
                        indicators=indicator_meta,
                    )
                # 達到 +10% ROE 時鎖定至少 +4%
                if highest_roe >= 10.0 and cur_roe < 4.0 and is_green_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.SHORT,
                        price=price,
                        close_ratio=1.0,
                        reason="階梯鎖利觸發 (浮盈自+10%反彈，鎖住保底 +4% ROE 出場)",
                        indicators=indicator_meta,
                    )

                # ─────────────────────────────────────────────────────────────────
                # 出場觸發 a：波段力竭反轉 (WAVE_END) —— 三大硬性一票否決 (VETO_HOLD)
                # ─────────────────────────────────────────────────────────────────
                curr_bull_body = price - open_price
                prev_bear_body = prev_open - prev_close
                has_completed_wave = bool(current_position.extra.get("touched_kc_outer") or low_price <= kc_lower_in)
                is_bull_engulf = (
                    price > open_price
                    and curr_bull_body >= max(prev_bear_body, 0.35 * atr)
                    and price >= prev_open
                    and price > ma5
                    and ma5 > prev_ma5
                )

                # 判定是否有連續 2 根反向實體 K 線收盤站穩 KC 中軌另一側
                two_bars_above_kc = (
                    price > open_price and price > kc_mid
                    and prev_close > prev_open and prev_close > prev_kc_mid
                )

                if has_completed_wave and is_bull_engulf and is_green_candle:
                    # 【否決1：波段中軌順向續抱鐵律】
                    # 僅在「尚未啟動鎖利」的初期持倉階段才受中軌防洗攔截；已啟動鎖利後保護利潤為最高優先級！
                    if not is_profit_lock_active and kc_mid_slope < 0 and price <= kc_mid:
                        pass  # VETO_HOLD
                    # 【否決2：波段未實質展開防洗保護】
                    # ROE < 8% 或最大浮動跌幅 < 1.0 * ATR，波段尚未拉開利潤空間，嚴禁在成本區洗盤出場！
                    elif not is_profit_lock_active and (highest_roe < 8.0 or peak_gain_atr < 1.0):
                        pass  # VETO_HOLD
                    # 【否決3：放寬中軌回踩容忍度】
                    # 即使反彈瞬間微幅刺穿中軌，只要沒有連續 2 根收盤站穩中軌上方且中軌未反向拐頭，一律續抱！
                    elif not is_profit_lock_active and not two_bars_above_kc and kc_mid_slope <= 0:
                        pass  # VETO_HOLD
                    else:
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.SHORT,
                            price=price,
                            close_ratio=1.0,
                            reason="波段力竭反轉平倉 (跌破KC外軌後大實體陽線吞沒前棒且站上MA5)",
                            indicators=indicator_meta,
                        )

                # ─────────────────────────────────────────────────────────────────
                # 出場觸發 b：趨勢正式反轉
                # ─────────────────────────────────────────────────────────────────
                # 連續 2 根反向實體 K 線收盤明確站穩 KC 中軌另一側，且 MA5 反向交叉 MA15
                ma5_golden_cross_ma15 = ma5 > ma15
                if two_bars_above_kc and ma5_golden_cross_ma15 and is_green_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.SHORT,
                        price=price,
                        close_ratio=1.0,
                        reason="趨勢正式反轉平空 (連續2根實體陽線收盤站上KC中軌且MA5站上MA15)",
                        indicators=indicator_meta,
                    )

                # 【開倉前 10 根 K 線保護期】：允許 KC 中軌慢慢轉平展開；只要無連續 2 根破位，禁止平倉
                if bars_held < self.config.initial_protection_bars:
                    if two_bars_above_kc and is_green_candle:
                        return TradeIntent(
                            intent_type=IntentType.CLOSE_ALL,
                            symbol=symbol,
                            side=Side.SHORT,
                            price=price,
                            close_ratio=1.0,
                            reason="開倉保護期連續2根反向實體站上KC中軌破位，止損出場",
                            indicators=indicator_meta,
                        )
                    return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_SHORT_INITIAL_PROTECTION")

                # 【波段中繼抗洗盤】：持倉期間只要「KC 中軌保持順向」且「無連續 2 根反向實體 K 線收盤站穩 KC 中軌另一側」，中間小回調一律強制續抱！
                # 僅在未啟動鎖利時生效；若已啟動鎖利，走高點保護通道
                if not is_profit_lock_active and kc_mid_slope <= 1e-8 and not two_bars_above_kc:
                    return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_SHORT_WAVE_CONTINUATION")

                # 後續若已連續 2 根破位站穩中軌上方，執行止損離場
                if two_bars_above_kc and is_green_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.SHORT,
                        price=price,
                        close_ratio=1.0,
                        reason="連續2根反向實體陽線收盤站穩KC中軌上方，破位平空出場",
                        indicators=indicator_meta,
                    )

                # 若中軌斜率實質反轉向上，亦執行平倉離場
                if kc_mid_slope > 1e-8 and is_green_candle:
                    return TradeIntent(
                        intent_type=IntentType.CLOSE_ALL,
                        symbol=symbol,
                        side=Side.SHORT,
                        price=price,
                        close_ratio=1.0,
                        reason=f"KC中軌斜率實質反轉向上 ({kc_mid_slope:.6g})，平空出場",
                        indicators=indicator_meta,
                    )

                return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="HOLD_SHORT_TREND_ALIGNED")

        # ═════════════════════════════════════════════════════════════════════
        # 【情境 B：空手狀態評估進場 —— 精簡敏捷開倉漏斗】
        # ═════════════════════════════════════════════════════════════════════

        # 【第一層大方向過濾（Filter）—— 解除滯後限制，補上精準防盤整濾網】
        # 必要條件：
        #    做多：最新價格 > KC Middle（且近 4 根 K 線內曾處於中軌下方或剛完成突破），且 MA5 >= MA15
        #    做空：最新價格 < KC Middle（且近 4 根 K 線內曾處於中軌上方或剛完成跌破），且 MA5 <= MA15
        recent_bars = df.iloc[-4:] if len(df) >= 4 else df
        was_below_or_at_kc_long = any(
            float(r.get("low", float("inf"))) <= (float(r.get("kc_middle", 0.0)) + 0.15 * atr)
            or float(r.get("open", float("inf"))) <= float(r.get("kc_middle", 0.0))
            or float(r.get("close", float("inf"))) <= float(r.get("kc_middle", 0.0))
            for _, r in recent_bars.iterrows()
        )
        was_above_or_at_kc_short = any(
            float(r.get("high", float("-inf"))) >= (float(r.get("kc_middle", 0.0)) - 0.15 * atr)
            or float(r.get("open", float("-inf"))) >= float(r.get("kc_middle", 0.0))
            or float(r.get("close", float("-inf"))) >= float(r.get("kc_middle", 0.0))
            for _, r in recent_bars.iterrows()
        )

        # ═══ 【3 道防橫盤盤整硬條件（全部滿足才准開倉）】 ═══

        # 1. 【K 線實體動能門檻（擋掉盤整迷你小 K 線 / 十字星）】
        #    - 開倉當下，當前即時 K 線的實體長度 abs(current_price - current_open) 必須 >= 0.35 * ATR
        #    - 且收盤與中軌距離 >= 0.12 * ATR（已明確脫離中軌，非剛好在中軌邊緣）
        min_body = self.config.min_candle_body_atr_ratio * atr  # 0.35 * ATR
        kc_sep = self.config.kc_separation_atr_ratio * atr       # 0.12 * ATR
        body_ok_long = (candle_body >= min_body) and (price >= kc_mid + kc_sep)
        body_ok_short = (candle_body >= min_body) and (price <= kc_mid - kc_sep)

        # 2. 【均線發散間距門檻（擋掉 MA5 與 MA15 黏在一起的水平麻花捲）】
        #    - 開倉時，MA5 與 MA15 必須已經拉開基本距離且正在擴大：
        #      abs(MA5 - MA15) >= 0.15 * ATR 且 abs(MA5 - MA15) > abs(Prev_MA5 - Prev_MA15)
        prev_ma15_safe = float(prev["ma15"]) if "ma15" in prev.index and not math.isnan(prev["ma15"]) else ma15
        ma_gap_curr = abs(ma5 - ma15)
        ma_gap_prev = abs(prev_ma5 - prev_ma15_safe)
        min_ma_gap = self.config.min_ma_spread_atr_ratio * atr  # 0.15 * ATR
        ma_spread_ok = (ma_gap_curr >= min_ma_gap) and (ma_gap_curr > ma_gap_prev) if self.config.require_ma_diverging else True

        # 3. 【箱體突破確認（禁止在橫盤箱體內部原地開倉）】
        #    - 開多時：當前即時價格必須大於過去 6 根已收盤 K 線的最高價 (price > max(high[-6:]))，確認向上突破箱體
        #    - 開空時：當前即時價格必須小於過去 6 根已收盤 K 線的最低價 (price < min(low[-6:]))，確認向下跌破箱體
        closed_bars = df.iloc[:-1] if len(df) >= 2 else df
        past_6_bars = closed_bars.iloc[-self.config.box_breakout_bars:] if len(closed_bars) >= self.config.box_breakout_bars else closed_bars
        if len(past_6_bars) > 0:
            box_high_6 = float(past_6_bars["high"].max())
            box_low_6 = float(past_6_bars["low"].min())
            box_breakout_long = price > box_high_6
            box_breakout_short = price < box_low_6
        else:
            box_high_6 = price
            box_low_6 = price
            box_breakout_long = True
            box_breakout_short = True

        # ─── 整合所有條件（3道硬條件必須全部滿足才准開倉） ───
        long_filter = (
            (price > kc_mid)
            and was_below_or_at_kc_long
            and (ma5 >= ma15)
            and body_ok_long
            and ma_spread_ok
            and box_breakout_long
        )
        short_filter = (
            (price < kc_mid)
            and was_above_or_at_kc_short
            and (ma5 <= ma15)
            and body_ok_short
            and ma_spread_ok
            and box_breakout_short
        )

        # 【第二層動能進場觸發（Trigger）—— 破中軌即刻進場，不等上下軌】
        # 做多觸發：1. MA5 向上拐頭 (ma5 > prev_ma5) 2. 即時價格 >= MA5 3. 綠K陽線 (price > open_price)
        long_trigger = (ma5 > prev_ma5) and (price >= ma5) and (price > open_price)
        # 做空觸發：1. MA5 向下拐頭 (ma5 < prev_ma5) 2. 即時價格 <= MA5 3. 紅K陰線 (price < open_price)
        short_trigger = (ma5 < prev_ma5) and (price <= ma5) and (price < open_price)

        # 【第三層防追高追低 VETO —— 僅保留 2 項極端防呆】
        # 1. 反轉長影線攔截：開多時上影線 > 實體 60% 否決；開空時下影線 > 實體 60% 否決
        long_wick_veto = (candle_body > 0 and upper_wick > self.config.max_wick_to_body_ratio * candle_body)
        short_wick_veto = (candle_body > 0 and lower_wick > self.config.max_wick_to_body_ratio * candle_body)
        # 2. 極端乖離攔截：價格偏離 MA15 超過 3.0 * ATR 否決
        bias_veto = bias_atr > self.config.max_bias_atr

        indicator_meta.update({
            "long_filter": long_filter,
            "short_filter": short_filter,
            "long_trigger": long_trigger,
            "short_trigger": short_trigger,
            "long_wick_veto": long_wick_veto,
            "short_wick_veto": short_wick_veto,
            "bias_veto": bias_veto,
            "body_ok_long": body_ok_long,
            "body_ok_short": body_ok_short,
            "ma_spread_ok": ma_spread_ok,
            "ma_gap_curr": ma_gap_curr,
            "ma_gap_prev": ma_gap_prev,
            "min_ma_gap": min_ma_gap,
            "box_breakout_long": box_breakout_long,
            "box_breakout_short": box_breakout_short,
            "box_high_6": box_high_6,
            "box_low_6": box_low_6,
            "min_body": min_body,
            "kc_sep": kc_sep,
        })

        # ── 做多開倉判定 (OPEN_LONG) ──
        if long_filter and long_trigger and not long_wick_veto and not bias_veto:
            sl_price = max(kc_mid, price - 1.5 * atr) if atr > 0 else kc_mid
            tp_price = max(kc_upper_out, price + 1.5 * atr) if atr > 0 else price * 1.02
            return TradeIntent(
                intent_type=IntentType.OPEN_LONG,
                symbol=symbol,
                side=Side.LONG,
                price=price,
                amount_usdt=trade_amount,
                suggested_sl_price=sl_price,
                suggested_tp_price=tp_price,
                reason="妖幣波段啟動開多 (突破KC中軌+實體力度+均線發散+MA5拐頭+綠K)",
                indicators=indicator_meta,
            )

        # ── 做空開倉判定 (OPEN_SHORT) ──
        if short_filter and short_trigger and not short_wick_veto and not bias_veto:
            sl_price = min(kc_mid, price + 1.5 * atr) if atr > 0 else kc_mid
            tp_price = min(kc_lower_out, price - 1.5 * atr) if atr > 0 else price * 0.98
            return TradeIntent(
                intent_type=IntentType.OPEN_SHORT,
                symbol=symbol,
                side=Side.SHORT,
                price=price,
                amount_usdt=trade_amount,
                suggested_sl_price=sl_price,
                suggested_tp_price=tp_price,
                reason="妖幣波段啟動開空 (跌破KC中軌+實體力度+均線發散+MA5拐頭+紅K)",
                indicators=indicator_meta,
            )

        return TradeIntent(intent_type=IntentType.NONE, symbol=symbol, reason="NO_SETUP", indicators=indicator_meta)


# Alias for naming consistency
KCMaOiMemeStrategy = KCMaOIStrategy
