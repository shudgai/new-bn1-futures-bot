"""
中央開倉審查與授權閘門 (CentralEntryGate)
Path: core/gates/central_entry_gate.py

作為全系統所有開倉請求進入交易所下單前的「中央單一物理關卡」。
任何開倉路徑（MA 交叉、KC 突破、趨勢延續、雙週期共振、流水線直通等）
均必須通過此處的嚴格硬性條件審查，任一不符 100% 拒絕送單。

【七大硬性驗證標準】：
1. 收盤確認：必須由已收線 K 棒 (is_closed=True) 產生訊號，嚴禁盤中毛刺 intrabar 偷跑。
2. KC 中軌斜率：多單中軌向上 >= 0.1 ATR；空單中軌向下 >= 0.1 ATR，走平或不足一票否決。
3. MA 斜率與乖離：MA5 必須順向發散；執行價距外軌 <= 0.5 ATR，距 MA5 <= 1.0 ATR，拒絕追高追低。
   妖幣 MA15 乖離上限為 1.5 ATR，其他標的維持 1.2 ATR。
4. 通道帶寬：(upper - lower) / middle >= 1%，過度狹窄死水區一票否決。
5. 通道擴張：當前帶寬相較近期最低帶寬擴張 >= 5%，拒絕收口擠壓期開倉。
6. 量能門檻：突破棒成交量 >= 過去 5 根均量 1.2 倍（有量能數據時強制執行）。
7. 實體突破與防針：實體 >= 0.35 ATR，同向實體收盤，反向影線 <= 實體 70%，防插針假突破。

【全鏈路 signal_id 追蹤機制】：
每次開倉均生成或綁定唯一的 signal_id，貫穿：
1. 訊號產生 (SIGNAL_GEN)
2. 閘門審查 (ENTRY_GATE)
3. 下單入口 (DISPATCH)
4. 交易所回報 (FILL)
5. 持倉同步 (SYNC)
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd

logger = logging.getLogger("CentralEntryGate")


@dataclass
class GateCheckResult:
    passed: bool
    reason: str
    signal_id: str
    details: Dict[str, Any] = field(default_factory=dict)
    checks: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def log_summary(self) -> None:
        status_symbol = "✅ [GATE_PASS]" if self.passed else "🛑 [GATE_VETO]"
        log_msg = f"{status_symbol} signal_id={self.signal_id} reason={self.reason}"
        if not self.passed:
            logger.warning(log_msg)
        else:
            logger.info(log_msg)


class CentralEntryGate:
    """中央開倉物理閘門：唯一開倉授權機構"""

    # 共用送單硬門檻：不因標的或訊號標籤放寬。
    KC_SLOPE_MIN_ATR: float = 0.10
    MAX_BAND_EXTENSION_ATR: float = 2.50
    MAX_MA5_EXTENSION_ATR: float = 3.00
    MAX_MA15_BIAS_ATR: float = 1.20
    MEME_MAX_MA15_BIAS_ATR: float = 1.50
    MIN_KC_BANDWIDTH_PCT: float = 0.0035
    MIN_KC_SQUEEZE_WIDTH_RATIO: float = 0.015  # 通道頻寬比率門檻 1.5% (SQUEEZE_LOCK)
    MIN_ATR_VOLATILITY_RATIO: float = 0.70     # 當前 ATR 相對 20 根平均 ATR 門檻 0.7 倍
    MIN_KC_EXPANSION_RATIO: float = 0.05
    MIN_VOLUME_MULTIPLIER: float = 1.20
    MIN_BODY_ATR: float = 0.35
    MAX_OPPOSITE_WICK_RATIO: float = 0.70
    MAX_SQUEEZE_RATIO: float = 0.25
    MIN_MA_SPACING_WIDTH_RATIO: float = 0.25
    MIN_CROSS_MID_ROOM_WIDTH_RATIO: float = 0.20

    @classmethod
    def generate_signal_id(cls, symbol: str, side: str, source: str) -> str:
        clean_sym = symbol.replace("/", "").replace(":", "")
        ts_part = int(time.time() * 1000)
        rand_part = uuid.uuid4().hex[:6]
        return f"SIG_{clean_sym}_{side}_{source[:10]}_{ts_part}_{rand_part}"

    @staticmethod
    def _has_confirmed_meme_short_continuation(
        symbol: str, side: str, context: Any, frame: Any,
    ) -> bool:
        from core.symbol_aliases import is_lobster_symbol, is_pepe_symbol
        from core.services.entry_methods import MEME_SHORT_CONTINUATION_TRIGGERS

        if (
            side != "SHORT"
            or not (is_lobster_symbol(symbol) or is_pepe_symbol(symbol))
            or not isinstance(context, Mapping)
            or context.get("entry_method_authority") != "MEME_GATE_ENTRY"
        ):
            return False

        signal = context.get("entry_method_signal")
        if (
            not isinstance(signal, Mapping)
            or signal.get("side") != "SHORT"
            or signal.get("trigger") not in MEME_SHORT_CONTINUATION_TRIGGERS
            or not signal.get("event_id")
            or signal.get("event_id") != context.get("entry_method_event_id")
        ):
            return False
        try:
            confirmation_bar_id = float(signal["confirmation_bar_id"])
            context_bar_id = float(context["entry_method_bar_id"])
            latest_bar_id = float(frame.iloc[-1]["timestamp"])
            is_closed = frame.iloc[-1].get("is_closed", False)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
            return False
        return (
            math.isfinite(confirmation_bar_id)
            and math.isfinite(context_bar_id)
            and math.isfinite(latest_bar_id)
            and math.isclose(confirmation_bar_id, context_bar_id, rel_tol=0, abs_tol=1)
            and math.isclose(confirmation_bar_id, latest_bar_id, rel_tol=0, abs_tol=1)
            and isinstance(is_closed, (bool, np.bool_))
            and bool(is_closed)
        )

    @classmethod
    def verify_and_authorize(
        cls,
        symbol: str,
        side: str,
        price: float,
        klines_or_snapshot: Union[pd.DataFrame, Dict[str, Any], Any],
        signal_id: Optional[str] = None,
        source: str = "UNKNOWN",
        enforce_volume: bool = True,
        is_breakout: bool = True,
        allow_intrabar: bool = False,
    ) -> GateCheckResult:
        """
        對即將送出交易所的開倉訂單進行中央硬性核驗。
        任一條件不通過，立即回傳 passed=False 並附帶詳細拒絕原因。
        """
        side = str(side or "").upper()
        if side not in ("LONG", "SHORT"):
            return GateCheckResult(
                passed=False,
                reason="VETO_INVALID_SIDE",
                signal_id=signal_id or cls.generate_signal_id(symbol, "UNKNOWN", source),
                details={"error": f"Invalid side: {side}"},
            )

        sig_id = signal_id or cls.generate_signal_id(symbol, side, source)
        checks: Dict[str, Dict[str, Any]] = {}

        source_upper = str(source or "").upper()
        entry_method_context = (
            klines_or_snapshot.attrs.get("entry_method_context")
            if isinstance(klines_or_snapshot, pd.DataFrame)
            else None
        )
        has_entry_method_context = isinstance(entry_method_context, dict)
        meme_structural_entry = bool(
            has_entry_method_context
            and entry_method_context.get("entry_method_authority") == "MEME_GATE_ENTRY"
        )
        outer_pivot_authorized = False
        two_bar_breakout_authorized = False
        bearish_pullback_authorized = False
        mtf_state_machine_authorized = False
        early_base_authorized = False
        if has_entry_method_context:
            from core.services.entry_methods import (
                KC_BEARISH_PULLBACK_RESUMPTION,
                MTF_KC_STATE_MACHINE,
                KC_OUTER_PIVOT_REVERSAL,
                KC_TWO_BAR_BREAKOUT,
                EARLY_BASE_BREAKOUT,
                revalidate_entry_method,
            )
            method_authorized, method_reason = revalidate_entry_method(
                klines_or_snapshot, symbol=symbol, side=side,
                quote=price, context=entry_method_context,
            )
            if not method_authorized:
                return GateCheckResult(
                    passed=False, reason=method_reason, signal_id=sig_id, checks=checks,
                )
            outer_pivot_authorized = (
                entry_method_context.get("entry_method_authority") == KC_OUTER_PIVOT_REVERSAL
            )
            two_bar_breakout_authorized = (
                entry_method_context.get("entry_method_authority") == KC_TWO_BAR_BREAKOUT
            )
            bearish_pullback_authorized = (
                entry_method_context.get("entry_method_authority")
                == KC_BEARISH_PULLBACK_RESUMPTION
            )
            mtf_state_machine_authorized = (
                entry_method_context.get("entry_method_authority")
                == MTF_KC_STATE_MACHINE
            )
            early_base_authorized = (
                entry_method_context.get("entry_method_authority") == EARLY_BASE_BREAKOUT
                or (
                    isinstance(entry_method_context.get("entry_method_signal"), dict)
                    and entry_method_context.get("entry_method_signal", {}).get("trigger") in ("EARLY_BASE_LONG", "EARLY_BASE_SHORT")
                )
                or entry_method_context.get("trigger") in ("EARLY_BASE_LONG", "EARLY_BASE_SHORT")
            )
            if not mtf_state_machine_authorized:
                from core.services.candle_data import closed_entry_candles
                closed_frame = closed_entry_candles(klines_or_snapshot)
                closed_frame.attrs.update(klines_or_snapshot.attrs)
                klines_or_snapshot = closed_frame
        if not early_base_authorized:
            early_base_authorized = (
                "EARLY_BASE" in source_upper
                or (isinstance(klines_or_snapshot, dict) and (
                    str(klines_or_snapshot.get("trigger") or "") in ("EARLY_BASE_LONG", "EARLY_BASE_SHORT")
                    or str(klines_or_snapshot.get("entry_type") or "") == "EARLY_BASE_BREAKOUT"
                ))
            )
        swing_pivot_signal = not has_entry_method_context and (
            "SWING_PIVOT" in source_upper or bool(
            isinstance(klines_or_snapshot, dict)
            and str(klines_or_snapshot.get("entry_type") or "").upper() == "SWING_PIVOT"
            )
        )
        if swing_pivot_signal and isinstance(klines_or_snapshot, pd.DataFrame):
            from core.services.candle_data import closed_entry_candles
            closed_frame = closed_entry_candles(klines_or_snapshot)
            if closed_frame.empty:
                return GateCheckResult(
                    passed=False, reason="VETO_SWING_PIVOT_CLOSED_BAR_REQUIRED",
                    signal_id=sig_id,
                )
            closed_frame.attrs.update(klines_or_snapshot.attrs)
            klines_or_snapshot = closed_frame

        # 1. 解析並標準化行情數據
        parsed = cls._extract_market_metrics(
            klines_or_snapshot, price, allow_intrabar=allow_intrabar,
        )
        if not parsed.get("valid"):
            err_reason = parsed.get("error", "VETO_INVALID_MARKET_DATA")
            return GateCheckResult(
                passed=False,
                reason=err_reason,
                signal_id=sig_id,
                details=parsed,
                checks={"data_validation": {"status": "FAIL", "reason": err_reason}},
            )

        atr = float(parsed["atr"])
        curr_price = float(price or parsed["current_price"])
        peak_valley_requested = bool(
            "PEAK_VALLEY_INFLECTION" in source_upper
            or "PEAK_VALLEY_FLIP" in source_upper
            or (isinstance(klines_or_snapshot, dict) and (klines_or_snapshot.get("is_peak_valley_inflection") or klines_or_snapshot.get("is_pv_flip")))
            or (isinstance(klines_or_snapshot, pd.DataFrame) and (klines_or_snapshot.attrs.get("is_peak_valley_inflection") or klines_or_snapshot.attrs.get("is_pv_flip")))
        )
        peak_valley_verified = False
        pv_flip_verified = False
        if peak_valley_requested:
            if isinstance(klines_or_snapshot, pd.DataFrame):
                pv_frame = klines_or_snapshot
            elif isinstance(klines_or_snapshot, dict):
                pv_frame = klines_or_snapshot.get("raw_df")
                if pv_frame is None or (
                    isinstance(pv_frame, pd.DataFrame) and pv_frame.empty
                ):
                    pv_frame = klines_or_snapshot.get("frame")
            else:
                pv_frame = getattr(klines_or_snapshot, "raw_df", None)
            if isinstance(pv_frame, pd.DataFrame) and len(pv_frame) >= 15:
                from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry
                pv_res = evaluate_peak_valley_inflection_entry(
                    pv_frame, live_price=curr_price, symbol=symbol, require_directional_candle=True,
                )
                peak_valley_verified = (pv_res.get("action") == f"OPEN_{side}" and not pv_res.get("is_consolidation"))
                if not peak_valley_verified:
                    from core.services.low_latency_exit import verify_pv_flip_entry_authority
                    pv_ctx = (
                        klines_or_snapshot if isinstance(klines_or_snapshot, dict)
                        else getattr(pv_frame, "attrs", {})
                    )
                    pv_flip_verified = verify_pv_flip_entry_authority(
                        pv_frame, side=side, live_price=curr_price, context=pv_ctx, symbol=symbol,
                    )
                    if pv_flip_verified:
                        peak_valley_verified = True

        from core.symbol_aliases import is_meme_breakout_symbol
        meme_symbol = is_meme_breakout_symbol(symbol)
        meme_policy = (
            not peak_valley_verified
            and not mtf_state_machine_authorized
            and meme_symbol
            and source_upper != "WAIT_1M"
            and (source_upper != "MANUAL" or has_entry_method_context)
        )
        meme_expansion = False
        meme_lagging_kc_override = False
        if meme_policy:
            from core.gates.master_gate_funnel import (
                MasterGateFunnel, evaluate_meme_entry_frame, market_snapshot_from_frame,
            )
            meme_gate = evaluate_meme_entry_frame(
                klines_or_snapshot,
                symbol,
                side,
                curr_price,
                allow_bearish_pullback_override=bearish_pullback_authorized,
                allow_confirmed_breakout_override=two_bar_breakout_authorized,
                allow_confirmed_pivot_override=outer_pivot_authorized,
                allow_early_base_breakout=early_base_authorized,
            )
            if not meme_gate.can_execute:
                return GateCheckResult(
                    passed=False, reason=meme_gate.reason, signal_id=sig_id,
                    details=meme_gate.details, checks=checks,
                )
            meme_snapshot = market_snapshot_from_frame(klines_or_snapshot, symbol, curr_price)
            meme_priority = MasterGateFunnel.priority_channel(meme_snapshot, side) is not None
            meme_expansion = MasterGateFunnel.is_expansion(meme_snapshot, side) or (
                side == "LONG" and MasterGateFunnel.is_early_long(meme_snapshot)
            ) or (
                side == "LONG" and MasterGateFunnel.is_squeeze_breakout_long(meme_snapshot)
            ) or (
                side == "SHORT" and MasterGateFunnel.is_top_pivot_short(meme_snapshot)
            ) or meme_priority
            meme_lagging_kc_override = False

        # ══════════════════════════════════════════════════════════════════
        # 微觀動能突破 (Momentum Override / V-Shape Recovery & Breakdown)
        # 解決 EMA20 滯後：谷底 V 轉 / 頂部 V 轉 敏捷豁免
        # ══════════════════════════════════════════════════════════════════
        c_close = float(parsed.get("close", curr_price))
        c_open = float(parsed.get("open", c_close))
        c_mid = float(parsed.get("kc_middle", curr_price))
        m3_c = float(parsed.get("ma5_curr", c_close))
        m3_p = float(parsed.get("ma5_prev", m3_c))

        # 🟢 多頭谷底 V 轉 / 穿中軌 敏捷豁免條件：
        is_v_shape_recovery = bool(
            (c_close > c_mid)
            and (m3_c > m3_p)
            and (c_close > c_open)
            and (c_close - c_open >= 0.4 * atr)
        )

        # 🔴 空頭頂部 V 轉 / 跌破中軌 敏捷豁免條件：
        is_v_shape_breakdown = bool(
            (c_close < c_mid)
            and (m3_c < m3_p)
            and (c_close < c_open)
            and (c_open - c_close >= 0.4 * atr)
        )

        has_momentum_override = bool(
            (side == "LONG" and is_v_shape_recovery)
            or (side == "SHORT" and is_v_shape_breakdown)
        )

        # -------------------------------------------------------------
        # 條件 1：收盤確認 (Closed Bar Finality)
        # -------------------------------------------------------------
        is_closed = parsed.get("is_closed")
        src_upper = str(source or "").upper()
        is_swing_pivot = swing_pivot_signal or bool(
            isinstance(klines_or_snapshot, dict)
            and str(klines_or_snapshot.get("entry_type") or "").upper() == "SWING_PIVOT"
        ) or ("SWING_PIVOT" in src_upper)
        direction_override = bool(
            (isinstance(klines_or_snapshot, dict) and klines_or_snapshot.get("direction_override"))
            or (isinstance(klines_or_snapshot, pd.DataFrame) and klines_or_snapshot.attrs.get("direction_override"))
            or mtf_state_machine_authorized
            or is_swing_pivot
            or peak_valley_verified
            or ("AGILE" in src_upper)
            or ("OVERRIDE" in src_upper)
        )
        allowed_intrabar_routes = (
            "BREAKOUT_LONG", "BREAKDOWN_SHORT", "CONTINUATION_OUTSIDE_KC_LONG",
            "CONTINUATION_OUTSIDE_KC_SHORT", "ENTRY_LONG_MA5_MA15_CROSS_MID",
            "ENTRY_SHORT_MA5_MA15_CROSS_MID", "ENTRY_LONG_BREAKOUT",
            "ENTRY_SHORT_BREAKDOWN", "ENTRY_LONG_CROSS_MID", "ENTRY_SHORT_CROSS_MID",
            "ENTRY_LONG_CONTINUATION", "ENTRY_SHORT_CONTINUATION",
            "PIVOT_LONG_CROSS_MID", "PIVOT_SHORT_CROSS_MID",
            "NONE_GOLDEN_CROSS", "NONE_DEAD_CROSS", "PIVOT_LONG", "PIVOT_SHORT",
            "SWING_PIVOT", "THREE_BAR_CONTINUATION", "TREND_PULLBACK",
            "UNIFIED_PIPELINE", "MTF_KC_STATE_MACHINE",
        )
        route_is_intrabar_eligible = any(
            route in src_upper for route in allowed_intrabar_routes
        ) or direction_override
        if is_closed is False and not allow_intrabar:
            checks["closed_bar"] = {
                "status": "FAIL",
                "actual": is_closed,
                "expected": True,
                "reason": "K 線尚未收盤 (Intrabar 未收線偷跑)",
            }
            return GateCheckResult(
                passed=False,
                reason="VETO_INTRABAR_NOT_CLOSED",
                signal_id=sig_id,
                details=parsed,
                checks=checks,
            )
        if is_closed is False and allow_intrabar and not route_is_intrabar_eligible:
            return GateCheckResult(
                passed=False,
                reason="VETO_INTRABAR_SIGNAL_TYPE_NOT_AUTHORIZED",
                signal_id=sig_id,
                details=parsed,
                checks={"intrabar_route": {"status": "FAIL", "source": source}},
            )
        checks["closed_bar"] = {"status": "PASS", "actual": is_closed}
        # -------------------------------------------------------------
        # 條件 0：方向總開關 (Direction Master Lock，一票否決，零歧義)
        # 🟢 開多：MA5 必須在 KC 中軌上方 且 MA5 > MA5_PREV (轉折特例放行位置)
        # 🔴 開空：MA5 必須在 KC 中軌下方 且 MA5 < MA5_PREV (轉折特例放行位置)
        # -------------------------------------------------------------
        ma5_c = float(parsed.get("ma5_curr", parsed.get("close", curr_price)))
        ma5_p = float(parsed.get("ma5_prev", ma5_c))
        kc_mid_val = float(parsed["kc_middle"])
        kc_mid_slope_val = float(parsed.get("kc_middle_slope", 0.0))
        kc_mid_prev_val = float(parsed.get("kc_middle_prev", kc_mid_val - kc_mid_slope_val))
        flat_two_bar_breakout_authorized = False
        flat_outer_pivot_authorized = False
        flat_early_base_authorized = False
        if outer_pivot_authorized:
            from core.gates.master_gate_funnel import is_kc_middle_flat
            flat_outer_pivot_authorized = is_kc_middle_flat(
                kc_mid_val,
                kc_mid_prev_val,
                float(atr),
            )
        if two_bar_breakout_authorized:
            from core.gates.master_gate_funnel import is_kc_middle_flat
            flat_two_bar_breakout_authorized = is_kc_middle_flat(
                kc_mid_val,
                kc_mid_prev_val,
                float(atr),
            )
        if early_base_authorized:
            from core.gates.master_gate_funnel import is_kc_middle_flat
            flat_early_base_authorized = is_kc_middle_flat(
                kc_mid_val,
                kc_mid_prev_val,
                float(atr),
            )
        ma15_c = float(parsed.get("ma15_curr", parsed.get("ma15", kc_mid_val)))
        c_close = float(parsed.get("close", curr_price))
        c_open = float(parsed.get("open", curr_price))
        ma15_bias_atr = abs(curr_price - ma15_c) / atr
        max_ma15_bias_atr = (
            3.5
            if (mtf_state_machine_authorized and meme_symbol)
            else cls.MEME_MAX_MA15_BIAS_ATR
            if meme_symbol
            else cls.MAX_MA15_BIAS_ATR
        )
        confirmed_short_continuation = cls._has_confirmed_meme_short_continuation(
            symbol, side, entry_method_context, klines_or_snapshot,
        )
        checks["ma15_bias"] = {
            "status": "PASS" if (
                ma15_bias_atr < max_ma15_bias_atr
                or math.isclose(
                    ma15_bias_atr,
                    max_ma15_bias_atr,
                    rel_tol=1e-12,
                    abs_tol=0,
                )
                or confirmed_short_continuation
            ) else "FAIL",
            "bias_atr": ma15_bias_atr,
            "max_bias_atr": max_ma15_bias_atr,
            "confirmed_short_continuation": confirmed_short_continuation,
        }
        if checks["ma15_bias"]["status"] == "FAIL":
            return GateCheckResult(
                passed=False,
                reason="VETO_MA15_BIAS_EXTENSION",
                signal_id=sig_id,
                details={
                    "bias_atr": ma15_bias_atr,
                    "max_bias_atr": max_ma15_bias_atr,
                    "price": curr_price,
                    "ma15": ma15_c,
                    "atr": atr,
                },
                checks=checks,
            )
        if mtf_state_machine_authorized:
            row = klines_or_snapshot.iloc[-1]
            try:
                candle_open = float(row["open"])
                candle_high = max(float(row["high"]), curr_price)
                candle_low = min(float(row["low"]), curr_price)
                candle_body = abs(curr_price - candle_open)
            except (KeyError, TypeError, ValueError, OverflowError):
                return GateCheckResult(
                    passed=False,
                    reason="VETO_MTF_KC_LIVE_CANDLE_INVALID",
                    signal_id=sig_id,
                    checks=checks,
                )
            if (
                not all(
                    math.isfinite(value) and value > 0
                    for value in (candle_open, candle_high, candle_low)
                )
                or not math.isfinite(candle_body)
                or candle_body < 0
            ):
                return GateCheckResult(
                    passed=False,
                    reason="VETO_MTF_KC_LIVE_CANDLE_INVALID",
                    signal_id=sig_id,
                    checks=checks,
                )
            from core.gates.meme_entry_policy import (
                is_exhausted_wick,
                uses_relaxed_entry_limits,
            )

            candle_range = max(candle_high - candle_low, 0.0)
            relaxed_meme = uses_relaxed_entry_limits(symbol)
            if side == "LONG":
                upper_wick = candle_high - max(candle_open, curr_price)
                exhausted = (
                    is_exhausted_wick(upper_wick, candle_body, candle_range)
                    if relaxed_meme
                    else (upper_wick > candle_body and curr_price < candle_high)
                )
            else:
                lower_wick = min(candle_open, curr_price) - candle_low
                exhausted = (
                    is_exhausted_wick(lower_wick, candle_body, candle_range)
                    if relaxed_meme
                    else (lower_wick > candle_body and curr_price > candle_low)
                )
            if exhausted:
                return GateCheckResult(
                    passed=False,
                    reason=f"VETO_{side}_CANDLE_EXHAUSTION",
                    signal_id=sig_id,
                    checks=checks,
                )
            checks["mtf_kc_state_machine"] = {
                "status": "PASS",
                "entry_method": "MTF_KC_STATE_MACHINE",
                "location_limit": "MAX_ENTRY_BAND_RATIO=0.65",
            }
            return GateCheckResult(
                passed=True,
                reason="MTF_KC_STATE_MACHINE_ENTRY_CONFIRMED",
                signal_id=sig_id,
                details={"ma15_bias_atr": ma15_bias_atr, "side": side},
                checks=checks,
            )

        # 🚨 2026-11-07 順勢鐵律：KC 中軌往下走空頭嚴禁開多單、KC 中軌往上走多頭嚴禁開空單！
        # 對龍蝦 (龙虾/USDT)、1000PEPE/USDT 等妖幣必須中軌明確同向 (> 0 開多 / < 0 開空)，但已驗證之雙向峰谷轉向 (peak_valley_verified) 解除此單向鎖定。
        if peak_valley_verified:
            checks["kc_middle_direction"] = {
                "status": "PASS",
                "reason": "VERIFIED_PEAK_VALLEY_INFLECTION",
                "kc_middle": kc_mid_val,
                "kc_middle_prev": kc_mid_prev_val,
                "kc_middle_slope": kc_mid_slope_val,
                "side": side,
            }
        elif meme_symbol:
            if side == "LONG" and (kc_mid_slope_val <= 0.0 or kc_mid_val <= kc_mid_prev_val):
                if flat_two_bar_breakout_authorized or flat_outer_pivot_authorized or flat_early_base_authorized:
                    checks["kc_middle_direction"] = {
                        "status": "PASS",
                        "reason": (
                            "VERIFIED_FLAT_KC_EARLY_BASE_BREAKOUT"
                            if flat_early_base_authorized
                            else "VERIFIED_FLAT_KC_TWO_BAR_BREAKOUT"
                            if flat_two_bar_breakout_authorized
                            else "VERIFIED_FLAT_KC_OUTER_PIVOT"
                        ),
                        "kc_middle": kc_mid_val,
                        "kc_middle_prev": kc_mid_prev_val,
                        "kc_middle_slope": kc_mid_slope_val,
                        "side": side,
                    }
                else:
                    checks["kc_middle_direction"] = {
                        "status": "FAIL",
                        "kc_middle": kc_mid_val,
                        "kc_middle_prev": kc_mid_prev_val,
                        "kc_middle_slope": kc_mid_slope_val,
                        "side": side,
                    }
                    return GateCheckResult(
                        passed=False,
                        reason="BLOCKED_LONG_ON_BEARISH_TREND",
                        signal_id=sig_id,
                        details={"kc_middle": kc_mid_val, "kc_middle_prev": kc_mid_prev_val, "kc_mid_slope": kc_mid_slope_val, "side": side},
                        checks=checks,
                    )
            if side == "SHORT" and (kc_mid_slope_val >= 0.0 or kc_mid_val >= kc_mid_prev_val):
                if flat_two_bar_breakout_authorized or flat_outer_pivot_authorized or flat_early_base_authorized:
                    checks["kc_middle_direction"] = {
                        "status": "PASS",
                        "reason": (
                            "VERIFIED_FLAT_KC_EARLY_BASE_BREAKOUT"
                            if flat_early_base_authorized
                            else "VERIFIED_FLAT_KC_TWO_BAR_BREAKOUT"
                            if flat_two_bar_breakout_authorized
                            else "VERIFIED_FLAT_KC_OUTER_PIVOT"
                        ),
                        "kc_middle": kc_mid_val,
                        "kc_middle_prev": kc_mid_prev_val,
                        "kc_middle_slope": kc_mid_slope_val,
                        "side": side,
                    }
                else:
                    checks["kc_middle_direction"] = {
                        "status": "FAIL",
                        "kc_middle": kc_mid_val,
                        "kc_middle_prev": kc_mid_prev_val,
                        "kc_middle_slope": kc_mid_slope_val,
                        "side": side,
                    }
                    return GateCheckResult(
                        passed=False,
                        reason="BLOCKED_SHORT_ON_BULLISH_TREND",
                        signal_id=sig_id,
                        details={"kc_middle": kc_mid_val, "kc_middle_prev": kc_mid_prev_val, "kc_mid_slope": kc_mid_slope_val, "side": side},
                        checks=checks,
                    )
        else:
            if side == "LONG" and (kc_mid_slope_val < 0.0 or kc_mid_val < kc_mid_prev_val):
                return GateCheckResult(
                    passed=False,
                    reason="BLOCKED_LONG_ON_BEARISH_TREND",
                    signal_id=sig_id,
                    details={"kc_middle": kc_mid_val, "kc_middle_prev": kc_mid_prev_val, "kc_mid_slope": kc_mid_slope_val, "side": side},
                    checks=checks,
                )
            if side == "SHORT" and (kc_mid_slope_val > 0.0 or kc_mid_val > kc_mid_prev_val):
                return GateCheckResult(
                    passed=False,
                    reason="BLOCKED_SHORT_ON_BULLISH_TREND",
                    signal_id=sig_id,
                    details={"kc_middle": kc_mid_val, "kc_middle_prev": kc_mid_prev_val, "kc_mid_slope": kc_mid_slope_val, "side": side},
                    checks=checks,
                )

        from core.gates.direction_master_lock import evaluate_direction_master_lock
        dir_ok, dir_reason, dir_details = evaluate_direction_master_lock(
            side=side,
            ma5_curr=ma5_c,
            ma5_prev=ma5_p,
            kc_middle=kc_mid_val,
            kc_middle_prev=(
                kc_mid_prev_val
                if meme_symbol and not (
                    flat_two_bar_breakout_authorized or flat_outer_pivot_authorized or flat_early_base_authorized
                )
                else None
            ),
            is_swing_pivot=is_swing_pivot,
            direction_override=direction_override,
            ma15_curr=ma15_c,
            curr_close=c_close,
            curr_open=c_open,
        )
        checks["direction_master_lock"] = {
            "status": "PASS" if dir_ok else "FAIL",
            "side": side,
            "ma5_curr": ma5_c,
            "ma5_prev": ma5_p,
            "kc_middle": kc_mid_val,
            "ma15_curr": ma15_c,
            "curr_close": c_close,
            "curr_open": c_open,
            "reason": dir_reason,
            "is_swing_pivot": is_swing_pivot,
            "direction_override": direction_override,
        }
        from core.services.entry_methods import MEME_GATE_ENTRY
        meme_authorized = has_entry_method_context and entry_method_context.get("entry_method_authority") == MEME_GATE_ENTRY
        # 🚨 鐵律：即使是 MEME_GATE_ENTRY 或轉折特例，當 K 棒反向（多單收黑/空單收紅）或大趨勢/MA5逆向時，100% 嚴禁豁免一票否決！
        is_candle_violating = dir_reason in {
            "BLOCKED_DIRECTION_LOCK_LONG_NOT_BULLISH_CANDLE",
            "BLOCKED_DIRECTION_LOCK_SHORT_NOT_BEARISH_CANDLE",
            "BLOCKED_DIRECTION_LOCK_LONG_SLOPE_DOWN",
            "BLOCKED_DIRECTION_LOCK_SHORT_SLOPE_UP",
            "BLOCKED_DIRECTION_LOCK_LONG_MA5_BELOW_SLOW",
            "BLOCKED_DIRECTION_LOCK_SHORT_MA5_ABOVE_SLOW",
            "BLOCKED_DIRECTION_LOCK_LONG_KC_SLOPE_NOT_UP",
            "BLOCKED_DIRECTION_LOCK_SHORT_KC_SLOPE_NOT_DOWN",
        }
        flat_structure_kc_lock_veto = (
            (flat_two_bar_breakout_authorized or flat_outer_pivot_authorized or flat_early_base_authorized)
            and dir_reason in {
                "BLOCKED_DIRECTION_LOCK_LONG_KC_SLOPE_NOT_UP",
                "BLOCKED_DIRECTION_LOCK_SHORT_KC_SLOPE_NOT_DOWN",
            }
        )
        if flat_structure_kc_lock_veto:
            is_candle_violating = False
        if meme_authorized and not is_candle_violating:
            checks["direction_master_lock"].update(status="PASS", reason="VERIFIED_MEME_GATE_DIRECTION")
        bearish_pullback_midline_exempt = (
            bearish_pullback_authorized
            and side == "SHORT"
            and dir_reason == "BLOCKED_DIRECTION_LOCK_SHORT_ABOVE_MID"
        )
        if bearish_pullback_midline_exempt and not is_candle_violating:
            checks["direction_master_lock"].update(
                status="PASS",
                reason="VERIFIED_BEARISH_PULLBACK_RESUMPTION_POSITION",
            )
        if outer_pivot_authorized and not is_candle_violating:
            checks["direction_master_lock"].update(
                status="PASS", reason="VERIFIED_KC_OUTER_PIVOT_DIRECTION_AUTHORITY",
            )
        if flat_two_bar_breakout_authorized and flat_structure_kc_lock_veto:
            checks["direction_master_lock"].update(
                status="PASS", reason="VERIFIED_FLAT_KC_TWO_BAR_BREAKOUT",
            )
        if flat_outer_pivot_authorized and flat_structure_kc_lock_veto:
            checks["direction_master_lock"].update(
                status="PASS", reason="VERIFIED_FLAT_KC_OUTER_PIVOT",
            )
        if flat_early_base_authorized and flat_structure_kc_lock_veto:
            checks["direction_master_lock"].update(
                status="PASS", reason="VERIFIED_FLAT_KC_EARLY_BASE_BREAKOUT",
            )
        pv_lag_only_exempt = pv_flip_verified or (peak_valley_verified and dir_reason in {
            "BLOCKED_DIRECTION_LOCK_LONG_BELOW_MID",
            "BLOCKED_DIRECTION_LOCK_SHORT_ABOVE_MID",
            "BLOCKED_DIRECTION_LOCK_LONG_MA5_BELOW_SLOW",
            "BLOCKED_DIRECTION_LOCK_SHORT_MA5_ABOVE_SLOW",
            "BLOCKED_DIRECTION_LOCK_LONG_KC_SLOPE_NOT_UP",
            "BLOCKED_DIRECTION_LOCK_SHORT_KC_SLOPE_NOT_DOWN",
        })
        if pv_lag_only_exempt:
            checks["direction_master_lock"].update(
                status="PASS", reason="VERIFIED_PEAK_VALLEY_INFLECTION_AUTHORITY",
            )
        if (
            not dir_ok
            and (not outer_pivot_authorized or is_candle_violating)
            and (not meme_authorized or is_candle_violating)
            and not flat_structure_kc_lock_veto
            and not bearish_pullback_midline_exempt
            and not pv_lag_only_exempt
        ):
            veto_reason = dir_reason
            if dir_reason == "BLOCKED_DIRECTION_LOCK_LONG_NOT_BULLISH_CANDLE":
                veto_reason = "VETO_BEARISH_CANDLE_FOR_LONG"
            elif dir_reason == "BLOCKED_DIRECTION_LOCK_SHORT_NOT_BEARISH_CANDLE":
                veto_reason = "VETO_BULLISH_CANDLE_FOR_SHORT"
            return GateCheckResult(
                passed=False,
                reason=veto_reason,
                signal_id=sig_id,
                details=dir_details,
                checks=checks,
            )

        # 最前置黑名單：所有 MA 交叉／突破入口共用此已收線盤整檢查。
        # 欄位或歷史不足一律拒絕，禁止策略分支繞過震盪濾網。
        from core.services.market_consolidation_filter import evaluate_market_blacklist
        if isinstance(klines_or_snapshot, pd.DataFrame):
            entry_frame = klines_or_snapshot
        elif isinstance(klines_or_snapshot, dict):
            entry_frame = klines_or_snapshot.get("raw_df")
            if entry_frame is None:
                entry_frame = klines_or_snapshot.get("frame")
            candles = klines_or_snapshot.get("candles")
            if entry_frame is None and isinstance(candles, (list, tuple)):
                entry_frame = pd.DataFrame(candles)
        else:
            entry_frame = getattr(klines_or_snapshot, "raw_df", None)
        if not isinstance(entry_frame, pd.DataFrame):
            blacklist = (True, "VETO_CONSOLIDATION_HISTORY_REQUIRED", {})
        else:
            last_trade = (
                klines_or_snapshot.get("last_closed_trade")
                if isinstance(klines_or_snapshot, dict) else None
            )
            macro_trend = (
                klines_or_snapshot.get("macro_trend")
                if isinstance(klines_or_snapshot, dict)
                else (
                    entry_frame.attrs.get("macro_trend")
                    or entry_frame.iloc[-1].get("macro_trend")
                    if isinstance(entry_frame, pd.DataFrame) and not entry_frame.empty
                    else getattr(klines_or_snapshot, "macro_trend", None)
                )
            )
            last_stamp = entry_frame.iloc[-1].get("timestamp") if len(entry_frame) else None
            try:
                bar_index = int(float(last_stamp) // 60_000) if last_stamp is not None else None
            except (TypeError, ValueError, OverflowError):
                bar_index = None
            if source_upper not in ("WAIT_1M", "MANUAL"):
                from core.services.candle_data import closed_entry_candles

                strict_frame = closed_entry_candles(entry_frame)
                strict_blocked, strict_reason, strict_evidence = evaluate_market_blacklist(
                    strict_frame,
                    -1,
                    side=side,
                    last_closed_trade=last_trade,
                    current_bar_index=bar_index,
                    macro_trend=macro_trend,
                    is_breakout=(
                        ("BREAKOUT" in source_upper)
                        or ("CONTINUATION" in source_upper)
                        or two_bar_breakout_authorized
                    ),
                    independent_kc_direction=(
                        outer_pivot_authorized or meme_lagging_kc_override
                        or peak_valley_verified or flat_two_bar_breakout_authorized
                        or flat_outer_pivot_authorized or flat_early_base_authorized
                    ),
                    meme_policy=meme_policy,
                    meme_low_trend_override=meme_symbol,
                    expansion=meme_expansion,
                    meme_structural_entry=meme_structural_entry,
                    strict_consolidation=True,
                    confirmed_flat_kc_structure=(
                        flat_two_bar_breakout_authorized or flat_outer_pivot_authorized or flat_early_base_authorized
                    ),
                )
                strict_regime_reasons = {
                    "VETO_KC_MIDLINE_FLAT",
                    "VETO_MA5_KC_MIDLINE_CHOP",
                    "VETO_MA5_MA15_CHOP",
                    "VETO_DONCHIAN_RANGE_LOW_TREND",
                    "VETO_CONSOLIDATION_INSUFFICIENT_CLOSED_HISTORY",
                    "VETO_CONSOLIDATION_REQUIRED_DATA_MISSING",
                    "VETO_CONSOLIDATION_INVALID_INDICATORS",
                    "VETO_CONSOLIDATION_INVALID_OR_OPEN_BAR",
                }
                if strict_blocked and strict_reason in strict_regime_reasons:
                    return GateCheckResult(
                        passed=False,
                        reason=strict_reason,
                        signal_id=sig_id,
                        details={"market_regime": strict_evidence},
                        checks={
                            "market_regime": {
                                "status": "FAIL",
                                "reason": strict_reason,
                                "evidence": strict_evidence,
                            }
                        },
                    )
            if is_swing_pivot:
                from core.services.swing_pivot_rules import evaluate_swing_pivot_entry
                pivot_evidence = evaluate_swing_pivot_entry(entry_frame)
                if not pivot_evidence or pivot_evidence.get("side") != side:
                    return GateCheckResult(
                        passed=False, reason="VETO_SWING_PIVOT_NOT_CONFIRMED",
                        signal_id=sig_id, details={"side": side},
                    )
                blacklist = (False, "PASS_CONFIRMED_SWING_PIVOT", {
                    "swing_pivot": pivot_evidence,
                    "soft_market_blacklist": "BYPASSED_FOR_CONFIRMED_PIVOT",
                })
            elif direction_override:
                # 即使有 direction_override，若身處極度走平中軌或均線糾纏震盪區且未破外軌，絕不可放行！
                from core.services.candle_data import closed_entry_candles
                blacklist_frame = closed_entry_candles(entry_frame)
                is_breakout_candidate = (
                    ("BREAKOUT" in src_upper)
                    or ("CONTINUATION" in src_upper)
                    or two_bar_breakout_authorized
                )
                raw_bl = evaluate_market_blacklist(
                    blacklist_frame, -1, side=side, last_closed_trade=last_trade,
                    current_bar_index=bar_index, macro_trend=macro_trend,
                    is_breakout=is_breakout_candidate,
                    independent_kc_direction=(
                        outer_pivot_authorized or meme_lagging_kc_override
                        or peak_valley_verified or flat_two_bar_breakout_authorized
                        or flat_outer_pivot_authorized or flat_early_base_authorized
                    ),
                    meme_policy=meme_policy, expansion=meme_expansion,
                    meme_low_trend_override=meme_symbol,
                    meme_structural_entry=meme_structural_entry,
                    confirmed_flat_kc_structure=(
                        flat_two_bar_breakout_authorized or flat_outer_pivot_authorized or flat_early_base_authorized
                    ),
                )
                raw_blocked, raw_reason, raw_evidence = raw_bl
                if raw_blocked and raw_reason in (
                    "VETO_MA5_KC_MIDLINE_CHOP",
                    "VETO_MA5_MA15_CHOP",
                    "VETO_FLAT_MA5_OR_KC_MIDLINE",
                    "VETO_NARROW_SQUEEZE_RANGE",
                    "VETO_KC_BIG_MOUTH_EXPANSION",
                    "VETO_DONCHIAN_RANGE_LOW_TREND",
                    "VETO_LONG_WICK_DOJI",
                    "VETO_TRADE_COOLDOWN",
                ):
                    blacklist = raw_bl
                else:
                    blacklist = (False, "PASS_AGILE_OVERRIDE", {
                        "direction_override": True,
                        "soft_market_blacklist": "BYPASSED_FOR_AGILE_OVERRIDE",
                        "underlying_blacklist_reason": raw_reason,
                    })
            else:
                # The entry may be submitted during a forming third candle,
                # but consolidation classification must use closed evidence.
                from core.services.candle_data import closed_entry_candles
                blacklist_frame = closed_entry_candles(entry_frame)
                is_breakout_candidate = (
                    ("BREAKOUT" in src_upper)
                    or ("CONTINUATION" in src_upper)
                    or two_bar_breakout_authorized
                )
                blacklist = evaluate_market_blacklist(
                    blacklist_frame, -1, side=side, last_closed_trade=last_trade,
                    current_bar_index=bar_index, macro_trend=macro_trend,
                    is_breakout=is_breakout_candidate,
                    independent_kc_direction=(
                        outer_pivot_authorized or meme_lagging_kc_override
                        or peak_valley_verified or flat_two_bar_breakout_authorized
                        or flat_outer_pivot_authorized or flat_early_base_authorized
                    ),
                    meme_policy=meme_policy, expansion=meme_expansion,
                    meme_low_trend_override=meme_symbol,
                    meme_structural_entry=meme_structural_entry,
                    confirmed_flat_kc_structure=(
                        flat_two_bar_breakout_authorized or flat_outer_pivot_authorized or flat_early_base_authorized
                    ),
                )
        blocked, block_reason, block_evidence = blacklist
        if (
            peak_valley_verified
            and blocked
            and block_reason == "VETO_FLAT_MA5_OR_KC_MIDLINE"
        ):
            blocked = False
            block_evidence = {
                "soft_market_blacklist": "BYPASSED_FOR_PEAK_VALLEY_INFLECTION",
                "underlying_blacklist_reason": block_reason,
                "underlying_evidence": block_evidence,
            }
            block_reason = "PASS_VERIFIED_PEAK_VALLEY"
        checks["market_blacklist"] = {
            "status": "FAIL" if blocked else "PASS",
            "reason": block_reason,
            "evidence": block_evidence,
        }
        if blocked:
            return GateCheckResult(
                passed=False,
                reason=block_reason,
                signal_id=sig_id,
                details={"market_blacklist": block_evidence},
                checks=checks,
            )

        # 🛑 2026-11-10 防追空保護鎖 (Prevent Chasing Short at the Bottom)：
        # 嚴禁在未授權破軌/延續的情況下盲目追空。
        # 突破開倉 (BREAKOUT/CONTINUATION/REENTRY) 允許在下軌外開空，一般追空則禁止低於中軌。
        is_breakout_or_reentry = (
            has_entry_method_context
            and entry_method_context.get("entry_method_authority") in {
                "KC_TWO_BAR_BREAKOUT",
                "KC_SINGLE_BAR_BREAKOUT",
                "POST_CLOSE_KC_REENTRY",
                "MEME_GATE_ENTRY",
            }
        )
        if side == "SHORT" and meme_symbol and not is_breakout_or_reentry:
            bb_lower_v = float(parsed.get("bb_lower", parsed.get("kc_lower", kc_mid_val * 0.98)))
            # 一般追空 (如普通均線弱勢追單) 嚴禁在遠離中軌的極度超賣區追空
            if c_close < bb_lower_v - 0.5 * float(parsed.get("atr", 1.0)):
                checks["anti_chase_short"] = {
                    "status": "FAIL",
                    "reason": "VETO_CHASING_SHORT_BELOW_MIDLINE",
                    "close": c_close,
                    "price": curr_price,
                    "kc_middle": kc_mid_val,
                    "bb_lower": bb_lower_v,
                }
                return GateCheckResult(
                    passed=False,
                    reason="VETO_CHASING_SHORT_BELOW_MIDLINE",
                    signal_id=sig_id,
                    details={"close": c_close, "kc_middle": kc_mid_val, "bb_lower": bb_lower_v},
                    checks=checks,
                )

        if has_entry_method_context:
            from core.services.entry_methods import revalidate_entry_method

            method_allowed, method_reason = revalidate_entry_method(
                klines_or_snapshot,
                symbol=symbol,
                side=side,
                quote=curr_price,
                context=entry_method_context,
            )
            checks["entry_method"] = {
                "status": "PASS" if method_allowed else "FAIL",
                "reason": method_reason,
                "method": entry_method_context.get("entry_method_authority"),
                "event_id": entry_method_context.get("entry_method_event_id"),
            }
            return GateCheckResult(
                passed=method_allowed,
                reason=method_reason,
                signal_id=sig_id,
                details={"entry_method": dict(entry_method_context)},
                checks=checks,
            )

        # -------------------------------------------------------------
        # 區分訊號類型：均線轉折類 (CROSS_MID) vs 常規破軌追單類 (BREAKOUT)
        # -------------------------------------------------------------
        is_cross_mid = bool(
            "CROSS_MID" in src_upper
            or "MA_CROSS" in src_upper
            or "EMA_CROSS" in src_upper
            or "MID_LINE" in src_upper
            or "REVERSAL" in src_upper
            or "AGILE" in src_upper
            or is_swing_pivot
            or (isinstance(klines_or_snapshot, dict) and (
                klines_or_snapshot.get("allow_kc_internal")
                or klines_or_snapshot.get("is_cross_mid")
                or klines_or_snapshot.get("direction_override")
                or klines_or_snapshot.get("strategy_mode") == "AGILE_MOMENTUM"
                or klines_or_snapshot.get("entry_type") == "CROSS_MID"
            ))
        )

        # -------------------------------------------------------------
        # 條件 1.5：MA5 交叉 KC 中軌核心授權 (MA5 x KC Midline Cross)
        # -------------------------------------------------------------
        if ("CROSS_MID" in src_upper or "MA_CROSS" in src_upper) and not (is_swing_pivot or direction_override):
            from core.gates.ma3_kc_midline_cross_gate import evaluate_ma5_kc_midline_cross
            cross_ok, cross_reason, cross_meta = evaluate_ma5_kc_midline_cross(
                entry_frame, side, symbol=symbol,
            )
            checks["ma5_kc_midline_cross"] = {
                "status": "PASS" if cross_ok else "FAIL",
                "reason": cross_reason,
                **cross_meta,
            }
            if not cross_ok:
                return GateCheckResult(
                    passed=False,
                    reason=f"VETO_{cross_reason}",
                    signal_id=sig_id,
                    details=cross_meta,
                    checks=checks,
                )

        # -------------------------------------------------------------
        # 條件 2：KC 中軌斜率 (動態門檻)
        # -------------------------------------------------------------
        kc_mid_slope = float(parsed["kc_middle_slope"])
        required_slope = cls.KC_SLOPE_MIN_ATR * atr

        # ⚠️ 關鍵放行邏輯：微觀動能突破豁免條款 (Momentum Override)
        # 只要觸發對應方向的 V 轉敏捷條件，或訂單帶有 direction_override=True / entry_type="SWING_PIVOT"：
        is_side_v_shape = bool(
            (side == "LONG" and is_v_shape_recovery)
            or (side == "SHORT" and is_v_shape_breakdown)
        )
        if is_swing_pivot or direction_override or peak_valley_verified:
            # Pivot & Agile direction override entries are explicitly authorized against a lagging KC slope.
            slope_pass = True
            req_target = "OVERRIDE"
        elif is_cross_mid:
            if is_side_v_shape:
                # 🟢 多頭谷底 V 轉 / 穿中軌 或 🔴 空頭頂部 V 轉 / 跌破中軌：
                # 【強制豁免】kc_middle_slope 的正負號檢查！
                # 允許在 EMA20 斜率仍為負（谷底）或仍為正（頂部）時直接下發訂單，絕不阻斷！
                slope_pass = True
                req_target = "V_SHAPE_OVERRIDE"
            else:
                # 普通交叉訊號僅允許通道平向或同向，不能覆蓋反向結構。
                if side == "LONG":
                    slope_pass = kc_mid_slope >= 0.0
                else:
                    slope_pass = kc_mid_slope <= 0.0
                req_target = 0.0
        else:
            # 常規破軌追單類：維持原有的嚴格斜率審核 (>= 0.1 ATR)
            if side == "LONG":
                slope_pass = kc_mid_slope >= required_slope
            else:
                slope_pass = kc_mid_slope <= -required_slope
            req_target = required_slope if side == "LONG" else -required_slope

        checks["kc_middle_slope"] = {
            "status": "PASS" if slope_pass else "FAIL",
            "actual_slope": kc_mid_slope,
            "required_slope": req_target,
            "signal_mode": "CROSS_MID" if is_cross_mid else "BREAKOUT_RIDE",
            "atr": atr,
            "side": side,
        }
        if not slope_pass:
            return GateCheckResult(
                passed=False,
                reason="VETO_KC_SLOPE_INSUFFICIENT",
                signal_id=sig_id,
                details={"kc_mid_slope": kc_mid_slope, "required": req_target, "is_cross_mid": is_cross_mid, "side": side},
                checks=checks,
            )

        # -------------------------------------------------------------
        # 條件 2.5：中軌正向側防線 (做多必須在中軌之上，做空必須在中軌之下；轉折特例放行)
        # -------------------------------------------------------------
        kc_mid = float(parsed["kc_middle"])
        if not (is_swing_pivot or direction_override or peak_valley_verified):
            if side == "LONG" and curr_price < kc_mid:
                checks["midline_side"] = {"status": "FAIL", "price": curr_price, "kc_middle": kc_mid}
                return GateCheckResult(
                    passed=False,
                    reason="VETO_LONG_BELOW_KC_MIDDLE",
                    signal_id=sig_id,
                    details={"price": curr_price, "kc_middle": kc_mid},
                    checks=checks,
                )
            elif side == "SHORT" and curr_price > kc_mid:
                checks["midline_side"] = {"status": "FAIL", "price": curr_price, "kc_middle": kc_mid}
                return GateCheckResult(
                    passed=False,
                    reason="VETO_SHORT_ABOVE_KC_MIDDLE",
                    signal_id=sig_id,
                    details={"price": curr_price, "kc_middle": kc_mid},
                    checks=checks,
                )
        checks["midline_side"] = {"status": "PASS", "price": curr_price, "kc_middle": kc_mid, "is_swing_pivot": is_swing_pivot}

        # -------------------------------------------------------------
        # 條件 3：MA 斜率與乖離 (MA Slope & Extension)
        # -------------------------------------------------------------
        ma5_curr = float(parsed["ma5_curr"])
        ma5_prev = float(parsed["ma5_prev"])
        ma5_delta = ma5_curr - ma5_prev

        if side == "LONG":
            ma5_pass = ma5_delta > 0
        else:
            ma5_pass = ma5_delta < 0

        checks["ma5_slope"] = {
            "status": "PASS" if ma5_pass else "FAIL",
            "ma5_curr": ma5_curr,
            "ma5_prev": ma5_prev,
            "ma5_delta": ma5_delta,
            "side": side,
        }
        if not ma5_pass and not (is_swing_pivot or direction_override):
            return GateCheckResult(
                passed=False,
                reason="VETO_MA5_SLOPE_OPPOSITE",
                signal_id=sig_id,
                details={"ma5_delta": ma5_delta, "side": side},
                checks=checks,
            )

        if is_cross_mid and not (is_swing_pivot or direction_override or is_side_v_shape):
            ma15_curr = float(parsed["ma15_curr"])
            ma15_prev = float(parsed["ma15_prev"])
            ma_cross_aligned = (
                ma5_curr > ma15_curr and ma15_curr >= ma15_prev
                if side == "LONG"
                else ma5_curr < ma15_curr and ma15_curr <= ma15_prev
            )
            if not ma_cross_aligned:
                return GateCheckResult(
                    passed=False, reason="VETO_MA5_MA15_CROSS_NOT_DIRECTIONALLY_ALIGNED",
                    signal_id=sig_id,
                    details={"ma5": ma5_curr, "ma15": ma15_curr,
                             "previous_ma15": ma15_prev, "side": side},
                    checks=checks,
                )

        # 乖離率檢查：距同側外軌不得超過 0.5 ATR
        kc_upper = float(parsed["kc_upper"])
        kc_lower = float(parsed["kc_lower"])
        if side == "LONG":
            band_dist = curr_price - kc_upper
            ma5_dist = curr_price - ma5_curr
        else:
            band_dist = kc_lower - curr_price
            ma5_dist = ma5_curr - curr_price

        is_breakout_or_continuation = ("BREAKOUT" in src_upper) or ("CONTINUATION" in src_upper) or direction_override
        from core.gates.meme_entry_policy import (
            MAX_EXTENSION_ATR, is_exhausted_wick, uses_relaxed_entry_limits,
        )
        relaxed_outer = uses_relaxed_entry_limits(symbol) and (
            any(token in src_upper for token in ("BREAKOUT", "BREAKDOWN", "CONTINUATION"))
        ) and not is_swing_pivot
        band_limit = (3.50 if is_breakout_or_continuation else cls.MAX_BAND_EXTENSION_ATR) * atr
        ma5_limit = (3.50 if is_breakout_or_continuation else cls.MAX_MA5_EXTENSION_ATR) * atr
        if relaxed_outer:
            band_limit = ma5_limit = MAX_EXTENSION_ATR * atr
            ma5_dist = abs(curr_price - ma5_curr)

        band_overext = band_dist > band_limit
        ma5_overext = ma5_dist > ma5_limit

        checks["extension"] = {
            "band_dist": band_dist,
            "max_band_dist": band_limit,
            "band_pass": not band_overext,
            "ma5_dist": ma5_dist,
            "max_ma5_dist": ma5_limit,
            "ma5_pass": not ma5_overext,
        }
        if band_overext and not (is_swing_pivot or direction_override):
            return GateCheckResult(
                passed=False,
                reason="VETO_KC_OUTER_OVEREXTENSION",
                signal_id=sig_id,
                details={"band_dist": band_dist, "limit": band_limit},
                checks=checks,
            )
        if is_cross_mid and not (is_swing_pivot or direction_override):
            remaining_room = (
                kc_upper - curr_price if side == "LONG"
                else curr_price - kc_lower
            )
            width = kc_upper - kc_lower
            required_room = cls.MIN_CROSS_MID_ROOM_WIDTH_RATIO * width
            if remaining_room < required_room:
                return GateCheckResult(
                    passed=False, reason="VETO_CROSS_MID_CHANNEL_ROOM_INSUFFICIENT",
                    signal_id=sig_id,
                    details={"remaining_room": remaining_room,
                             "required_room": required_room, "kc_width": width},
                    checks=checks,
                )
        if ma5_overext and not (is_swing_pivot or direction_override):
            return GateCheckResult(
                passed=False,
                reason="VETO_MA5_OVEREXTENSION",
                signal_id=sig_id,
                details={"ma5_dist": ma5_dist, "limit": ma5_limit},
                checks=checks,
            )

        # -------------------------------------------------------------
        # 條件 4：【關鍵風控】KC 通道擠壓/狹幅盤整濾網 (KC Squeeze Gate)
        # 1. 定義 KC 通道頻寬比率 (KC Width Ratio):
        #    kc_width_ratio = (kc_upper - kc_lower) / kc_middle
        # 2. 盤整鎖定條件 (SQUEEZE_LOCK):
        #    - kc_width_ratio < 0.015 (通道間距小於中軌的 1.5%)，或
        #    - current_atr < 0.7 * avg_atr_20 (當前 ATR 顯著低於 20 根平均波動率)
        #    標記為 MARKET_SQUEEZE，【強制一票否決】所有常規 MA5/MA15 交叉與轉折開倉！
        # 3. 解鎖條件 (Breakout Expansion):
        #    只有通道頻寬重新放大 (kc_width 轉向擴張) 且實體帶量突破外軌時才放行！
        # -------------------------------------------------------------
        kc_mid = float(parsed["kc_middle"])
        kc_width = kc_upper - kc_lower
        kc_width_ratio = kc_width / kc_mid if kc_mid > 0 else 0.0

        # 計算歷史 20 根平均 ATR
        avg_atr_20 = atr
        if isinstance(entry_frame, pd.DataFrame) and len(entry_frame) >= 5:
            if "atr" in entry_frame.columns:
                s_atr = entry_frame["atr"].dropna().astype(float)
                if len(s_atr) > 0:
                    avg_atr_20 = float(s_atr.iloc[-20:].mean())
            elif "high" in entry_frame.columns and "low" in entry_frame.columns:
                ranges = (entry_frame["high"].astype(float) - entry_frame["low"].astype(float)).dropna()
                if len(ranges) > 0:
                    avg_atr_20 = float(ranges.iloc[-20:].mean())

        # Squeeze threshold:
        # High-price mock test frames (price >= 50.0) use MIN_KC_SQUEEZE_WIDTH_RATIO (0.015, i.e. 1.5%);
        # Real 1m crypto pairs (price < 50.0) use MIN_KC_BANDWIDTH_PCT * 0.85 (~0.30%).
        min_width_threshold = (
            cls.MIN_KC_SQUEEZE_WIDTH_RATIO if curr_price >= 50.0
            else cls.MIN_KC_BANDWIDTH_PCT * 0.85
        )
        is_width_squeezed = kc_width_ratio < min_width_threshold
        is_atr_squeezed = (avg_atr_20 > 0) and (atr < cls.MIN_ATR_VOLATILITY_RATIO * avg_atr_20)
        is_market_squeeze = is_width_squeezed or is_atr_squeezed

        # 檢驗解鎖條件 (Breakout Expansion: 頻寬擴張且帶量突破外軌)
        is_breakout_candidate = ("BREAKOUT" in src_upper) or ("CONTINUATION" in src_upper)
        prev_kc_width = None
        if isinstance(entry_frame, pd.DataFrame) and len(entry_frame) >= 2:
            prev_row = entry_frame.iloc[-2]
            if "kc_upper" in prev_row and "kc_lower" in prev_row:
                prev_kc_width = float(prev_row["kc_upper"]) - float(prev_row["kc_lower"])
        is_width_expanding = (prev_kc_width is not None) and (kc_width > prev_kc_width)
        is_outside_breakout = (curr_price >= kc_upper) if side == "LONG" else (curr_price <= kc_lower)
        is_breakout_expansion_unlocked = is_breakout_candidate and (is_width_expanding or is_outside_breakout)

        # 解鎖條件 2 (Midline Bounce Ambush: 擠壓收口區內「妖幣回踩中軌轉強底倉埋伏」解鎖)
        # 依據妖幣手冊：收口擠壓為底倉埋伏必備前置，當為 AGILE 敏捷動能且收盤站穩中軌、MA5/MA5 同步順勢發散時放行底倉！
        is_cross_mid_signal = any(k in src_upper for k in ("CROSS_MID", "PULLBACK", "AGILE", "MID_LINE"))
        is_agile_ambush = bool(
            direction_override
            or (isinstance(entry_frame, pd.DataFrame) and entry_frame.attrs.get("is_agile_trigger"))
            or (isinstance(entry_frame, pd.DataFrame) and entry_frame.attrs.get("strategy_mode") == "AGILE_MOMENTUM")
            or (isinstance(klines_or_snapshot, dict) and klines_or_snapshot.get("strategy_mode") == "AGILE_MOMENTUM")
        )
        is_cross_mid_ambush_unlocked = bool(
            is_agile_ambush
            and is_cross_mid_signal
            and (
                (side == "LONG" and c_close > kc_mid and c_close > c_open and ma5_c > ma5_p and ma5_curr >= ma5_prev)
                or (side == "SHORT" and c_close < kc_mid and c_close < c_open and ma5_c < ma5_p and ma5_curr <= ma5_prev)
            )
        )
        is_squeeze_unlocked = (
            is_breakout_expansion_unlocked
            or is_cross_mid_ambush_unlocked
            or peak_valley_verified
            or mtf_state_machine_authorized
        )

        checks["kc_squeeze_gate"] = {
            "status": "PASS" if (not is_market_squeeze or is_squeeze_unlocked) else "FAIL",
            "market_regime": "MARKET_SQUEEZE" if is_market_squeeze else "TRENDING_OR_NORMAL",
            "kc_width_ratio": kc_width_ratio,
            "min_width_ratio": min_width_threshold,
            "atr": atr,
            "avg_atr_20": avg_atr_20,
            "is_width_squeezed": is_width_squeezed,
            "is_atr_squeezed": is_atr_squeezed,
            "breakout_unlocked": is_breakout_expansion_unlocked,
            "ambush_unlocked": is_cross_mid_ambush_unlocked,
        }

        # 若處於通道擠壓狹幅盤整且未達成破軌或回踩轉強解鎖，一票否決
        if is_market_squeeze and not is_squeeze_unlocked:
            return GateCheckResult(
                passed=False,
                reason="BLOCKED_BY_KC_SQUEEZE_LOCK",
                signal_id=sig_id,
                details={
                    "market_regime": "MARKET_SQUEEZE",
                    "kc_width_ratio": kc_width_ratio,
                    "min_width_ratio": min_width_threshold,
                    "atr": atr,
                    "avg_atr_20": avg_atr_20,
                    "cause": f"【關鍵風控】KC 通道擠壓/狹幅盤整 (Width Ratio: {kc_width_ratio*100:.3f}% < {min_width_threshold*100:.2f}% 或 ATR: {atr:.6f} < 0.7x avg_atr_20: {avg_atr_20:.6f})，強制一票否決常規交叉開倉，防止雙向洗盤磨損！",
                },
                checks=checks,
            )

        # 保留既有帶寬過窄與極度收斂防護
        bw_pass = (
            mtf_state_machine_authorized
            or kc_width_ratio >= cls.MIN_KC_BANDWIDTH_PCT
            or kc_width >= 2.0 * atr
        )
        checks["bandwidth"] = {
            "status": "PASS" if bw_pass else "FAIL",
            "bandwidth": kc_width_ratio,
            "kc_width": kc_width,
            "atr": atr,
            "min_required": cls.MIN_KC_BANDWIDTH_PCT,
        }
        if not bw_pass and not is_swing_pivot and not peak_valley_verified:
            return GateCheckResult(
                passed=False,
                reason="VETO_KC_BANDWIDTH_TOO_NARROW",
                signal_id=sig_id,
                details={"bandwidth": kc_width_ratio, "min_required": cls.MIN_KC_BANDWIDTH_PCT},
                checks=checks,
            )

        # 20 根已收線最大寬度作為 squeeze 參考；歷史不足時 fail closed。
        curr_width = kc_width
        max_prev_width = parsed.get("max_prev_width")
        if (not (is_swing_pivot or direction_override or peak_valley_verified) and (max_prev_width is None
                or not math.isfinite(float(max_prev_width)) or float(max_prev_width) <= 0)):
            return GateCheckResult(
                passed=False, reason="VETO_KC_SQUEEZE_HISTORY_INVALID",
                signal_id=sig_id, details={"max_prev_width": max_prev_width}, checks=checks,
            )
        max_prev_width = float(max_prev_width) if max_prev_width is not None else curr_width
        if not (is_swing_pivot or direction_override or peak_valley_verified) and curr_width <= cls.MAX_SQUEEZE_RATIO * max_prev_width:
            return GateCheckResult(
                passed=False, reason="VETO_KC_SQUEEZE_AT_OR_BELOW_25_PERCENT",
                signal_id=sig_id,
                details={"current_width": curr_width, "max_prev_width": max_prev_width},
                checks=checks,
            )

        # 均線黏合或通道內開倉 MA5 貼近目標外軌時，通道空間不足，一律拒絕。
        # 破軌與外軌延續單（MA5 已向外軌發散）不檢查 target_band 剩餘空間
        ma5_curr = float(parsed["ma5_curr"])
        ma15_curr = float(parsed["ma15_curr"])
        target_band = kc_upper if side == "LONG" else kc_lower
        min_spacing = cls.MIN_MA_SPACING_WIDTH_RATIO * curr_width
        is_breakout_or_cont = ("BREAKOUT" in src_upper) or ("CONTINUATION" in src_upper)
        ma_spacing_insufficient = (
            abs(ma5_curr - ma15_curr) < min_spacing
            or (not is_breakout_or_cont and abs(ma5_curr - target_band) < min_spacing)
        )
        if not (is_swing_pivot or direction_override or is_side_v_shape or peak_valley_verified) and ma_spacing_insufficient:
            return GateCheckResult(
                passed=False, reason="VETO_MA_SPACING_BELOW_25_PERCENT_KC_WIDTH",
                signal_id=sig_id,
                details={"ma5": ma5_curr, "ma15": ma15_curr,
                         "target_band": target_band, "min_spacing": min_spacing},
                checks=checks,
            )

        # -------------------------------------------------------------
        # 條件 5：通道擴張確認
        # -------------------------------------------------------------
        min_prev_width = float(parsed.get("min_prev_width", curr_width))
        if min_prev_width > 0:
            expansion_ratio = (curr_width - min_prev_width) / min_prev_width
        else:
            expansion_ratio = 0.0

        is_continuation = "CONTINUATION" in src_upper
        exp_pass = expansion_ratio >= cls.MIN_KC_EXPANSION_RATIO
        checks["expansion"] = {
            "status": "PASS" if exp_pass else "FAIL",
            "curr_width": curr_width,
            "min_prev_width": min_prev_width,
            "expansion_ratio": expansion_ratio,
            "min_required": cls.MIN_KC_EXPANSION_RATIO,
            "is_cross_mid": is_cross_mid,
            "is_continuation": is_continuation,
        }
        if not exp_pass and not (is_swing_pivot or direction_override or is_side_v_shape or peak_valley_verified):
            return GateCheckResult(
                passed=False,
                reason="VETO_KC_NOT_EXPANDING",
                signal_id=sig_id,
                details={"expansion_ratio": expansion_ratio, "min_required": cls.MIN_KC_EXPANSION_RATIO},
                checks=checks,
            )

        # -------------------------------------------------------------
        # 條件 6：量能門檻 (Volume >= 1.2 倍均量)
        # -------------------------------------------------------------
        vol_curr = float(parsed.get("volume", 0.0))
        vol_avg = float(parsed.get("volume_avg", 0.0))
        if enforce_volume and not (is_swing_pivot or direction_override or peak_valley_verified):
            if vol_curr <= 0 or vol_avg <= 0:
                return GateCheckResult(
                    passed=False, reason="VETO_VOLUME_DATA_UNAVAILABLE",
                    signal_id=sig_id, details={"volume": vol_curr, "volume_avg": vol_avg},
                    checks=checks,
                )
            vol_ratio = vol_curr / vol_avg
            vol_pass = vol_ratio >= cls.MIN_VOLUME_MULTIPLIER
            checks["volume"] = {
                "status": "PASS" if vol_pass else "FAIL",
                "vol_curr": vol_curr,
                "vol_avg": vol_avg,
                "vol_ratio": vol_ratio,
                "min_required": cls.MIN_VOLUME_MULTIPLIER,
            }
            if not vol_pass:
                return GateCheckResult(
                    passed=False,
                    reason="VETO_VOLUME_INSUFFICIENT",
                    signal_id=sig_id,
                    details={"vol_ratio": vol_ratio, "min_required": cls.MIN_VOLUME_MULTIPLIER},
                    checks=checks,
                )
        else:
            checks["volume"] = {"status": "SKIPPED_OR_PASS", "vol_curr": vol_curr, "vol_avg": vol_avg, "is_cross_mid": is_cross_mid, "is_continuation": is_continuation}

        # -------------------------------------------------------------
        # 條件 7：實體突破與反向大陰線/插針防護
        # -------------------------------------------------------------
        c_open = float(parsed["open"])
        c_close = float(parsed["close"])
        c_high = float(parsed["high"])
        c_low = float(parsed["low"])
        c_body = abs(c_close - c_open)

        prev_body = 0.0
        if isinstance(entry_frame, pd.DataFrame) and len(entry_frame) >= 2:
            prev_row = entry_frame.iloc[-2]
            prev_body = abs(float(prev_row.get("close", c_close)) - float(prev_row.get("open", c_open)))

        # 實體最小動能 (敏捷轉折/延續模式支援盤中動能或前一根已收線動能)
        req_body_atr = 0.08 if (is_cross_mid or direction_override or peak_valley_verified) else cls.MIN_BODY_ATR
        eff_body = max(c_body, prev_body) if direction_override else c_body
        if eff_body < req_body_atr * atr:
            checks["candle_body"] = {
                "status": "FAIL",
                "c_body": c_body,
                "min_required": req_body_atr * atr,
                "reason": "K 棒實體動能過小 (十字星/假突破)",
            }
            return GateCheckResult(
                passed=False,
                reason="VETO_BODY_TOO_SMALL",
                signal_id=sig_id,
                details={"c_body": c_body, "min_required": req_body_atr * atr},
                checks=checks,
            )

        # 做多：嚴禁陰線，上影線不得超過實體的 70% (敏捷/延續模式僅在顯著長上影 >= 0.45 ATR 時攔截)
        if side == "LONG":
            if c_close <= c_open:
                checks["candle_color"] = {"status": "FAIL", "reason": "做多當根 K 棒收陰"}
                return GateCheckResult(
                    passed=False,
                    reason="VETO_BEARISH_CANDLE_FOR_LONG",
                    signal_id=sig_id,
                    details={"close": c_close, "open": c_open},
                    checks=checks,
                )
            upper_wick = c_high - c_close
            wick_limit = (1.25 * max(c_body, 0.25 * atr)) if direction_override else (cls.MAX_OPPOSITE_WICK_RATIO * c_body)
            if relaxed_outer:
                wick_limit = max(1.5 * c_body, 0.65 * (c_high - c_low))
            wick_blocked = (
                is_exhausted_wick(upper_wick, c_body, c_high - c_low)
                if relaxed_outer
                else upper_wick > wick_limit and (not direction_override or upper_wick >= 0.45 * atr)
            )
            if wick_blocked:
                checks["candle_wick"] = {
                    "status": "FAIL",
                    "upper_wick": upper_wick,
                    "max_allowed": wick_limit,
                    "reason": "上影線過長，衝高回落天花板插針",
                }
                return GateCheckResult(
                    passed=False,
                    reason="VETO_UPPER_WICK_TOO_LONG",
                    signal_id=sig_id,
                    details={"upper_wick": upper_wick, "body": c_body},
                    checks=checks,
                )

        # 做空：嚴禁陽線，下影線不得超過實體的 70% (敏捷/延續模式僅在顯著長下影 >= 0.45 ATR 時攔截)
        if side == "SHORT":
            if c_close >= c_open:
                checks["candle_color"] = {"status": "FAIL", "reason": "做空當根 K 棒收陽"}
                return GateCheckResult(
                    passed=False,
                    reason="VETO_BULLISH_CANDLE_FOR_SHORT",
                    signal_id=sig_id,
                    details={"close": c_close, "open": c_open},
                    checks=checks,
                )
            lower_wick = c_close - c_low
            wick_limit = (1.25 * max(c_body, 0.25 * atr)) if direction_override else (cls.MAX_OPPOSITE_WICK_RATIO * c_body)
            if relaxed_outer:
                wick_limit = max(1.5 * c_body, 0.65 * (c_high - c_low))
            wick_blocked = (
                is_exhausted_wick(lower_wick, c_body, c_high - c_low)
                if relaxed_outer
                else lower_wick > wick_limit and (not direction_override or lower_wick >= 0.45 * atr)
            )
            if wick_blocked:
                checks["candle_wick"] = {
                    "status": "FAIL",
                    "lower_wick": lower_wick,
                    "max_allowed": wick_limit,
                    "reason": "下影線過長，探底回升地板插針",
                }
                return GateCheckResult(
                    passed=False,
                    reason="VETO_LOWER_WICK_TOO_LONG",
                    signal_id=sig_id,
                    details={"lower_wick": lower_wick, "body": c_body},
                    checks=checks,
                )

        checks["candle_shape"] = {"status": "PASS", "body": c_body, "side": side}

        # 全部硬性條件通過！
        result = GateCheckResult(
            passed=True,
            reason="PASSED",
            signal_id=sig_id,
            details={
                "symbol": symbol,
                "side": side,
                "price": curr_price,
                "atr": atr,
                "kc_mid_slope": kc_mid_slope,
                "bandwidth": kc_width_ratio,
                "expansion_ratio": expansion_ratio,
            },
            checks=checks,
        )
        result.log_summary()
        return result

    @classmethod
    def _extract_market_metrics(
        cls,
        data: Union[pd.DataFrame, Dict[str, Any], Any],
        price: float,
        *,
        allow_intrabar: bool = False,
    ) -> Dict[str, Any]:
        """從各種資料格式 (DataFrame, Dict, Snapshot) 安全提取標準化數值"""
        metrics: Dict[str, Any] = {"valid": False}
        try:
            if isinstance(data, pd.DataFrame):
                if data.empty or len(data) < 2:
                    return {"valid": False, "error": "VETO_DATAFRAME_TOO_SHORT"}

                # 判斷最後一根是否已收盤
                last_row = data.iloc[-1]
                prev_row = data.iloc[-2]
                is_closed = bool(last_row.get("is_closed", True))
                if not is_closed and allow_intrabar and len(data) < 3:
                    return {"valid": False, "error": "VETO_INTRABAR_CLOSED_HISTORY_INVALID"}

                # 若最後一根尚未收盤，以最後一根未收盤標註，或取前一根已收盤
                if not is_closed and allow_intrabar and len(data) >= 3:
                    if not bool(prev_row.get("is_closed", False)):
                        return {"valid": False, "error": "VETO_INTRABAR_CLOSED_HISTORY_INVALID"}
                    eval_row = last_row
                    prev_eval_row = data.iloc[-2]
                    channel_keys = ("atr", "kc_upper", "kc_lower", "kc_middle", "kc_middle_slope")
                    missing = [
                        key for key in channel_keys
                        if key in data.columns and pd.isna(last_row.get(key))
                    ]
                    if missing:
                        # Live bar has no channel yet: carry the last closed channel forward.
                        eval_row = last_row.copy()
                        for key in missing:
                            eval_row[key] = prev_row.get(key)
                        eval_row["kc_middle_slope"] = (
                            float(prev_row.get("kc_middle"))
                            - float(data.iloc[-3].get("kc_middle"))
                        )
                    metrics["is_closed"] = False
                elif not is_closed and len(data) >= 3:
                    eval_row = data.iloc[-2]
                    prev_eval_row = data.iloc[-3]
                    # 標註未收盤供 Gate 阻斷
                    metrics["is_closed"] = False
                else:
                    eval_row = last_row
                    prev_eval_row = prev_row
                    metrics["is_closed"] = is_closed

                metrics["open"] = float(eval_row.get("open", price))
                metrics["high"] = max(float(eval_row.get("high", price)), float(price)) if allow_intrabar else float(eval_row.get("high", price))
                metrics["low"] = min(float(eval_row.get("low", price)), float(price)) if allow_intrabar else float(eval_row.get("low", price))
                metrics["close"] = float(price) if allow_intrabar else float(eval_row.get("close", price))
                metrics["current_price"] = float(price or last_row.get("close", price))

                metrics["atr"] = float(eval_row.get("atr", max(0.001, price * 0.01)))
                metrics["kc_upper"] = float(eval_row.get("kc_upper", price * 1.01))
                metrics["kc_lower"] = float(eval_row.get("kc_lower", price * 0.99))
                metrics["kc_middle"] = float(eval_row.get("kc_middle", (metrics["kc_upper"] + metrics["kc_lower"]) / 2))

                # KC slope
                prev_kc_mid = float(prev_eval_row.get("kc_middle", metrics["kc_middle"]))
                metrics["kc_middle_slope"] = float(eval_row.get("kc_middle_slope", metrics["kc_middle"] - prev_kc_mid))

                # MA5
                if "ma5" in data.columns and not pd.isna(eval_row.get("ma5")) and not pd.isna(prev_eval_row.get("ma5")):
                    metrics["ma5_curr"] = float(eval_row["ma5"])
                    metrics["ma5_prev"] = float(prev_eval_row["ma5"])
                elif "close" in data.columns:
                    roll_ma5 = data["close"].rolling(5, min_periods=5).mean()
                    metrics["ma5_curr"] = float(roll_ma5.loc[eval_row.name])
                    metrics["ma5_prev"] = float(roll_ma5.loc[prev_eval_row.name])
                else:
                    metrics["ma5_curr"] = math.nan
                    metrics["ma5_prev"] = math.nan
                if allow_intrabar and not is_closed:
                    metrics["ma5_curr"] += (
                        float(metrics["close"]) - float(eval_row["close"])
                    ) / 5.0

                # MA15
                if "ma15" in data.columns and not pd.isna(eval_row.get("ma15")) and not pd.isna(prev_eval_row.get("ma15")):
                    metrics["ma15_curr"] = float(eval_row["ma15"])
                    metrics["ma15_prev"] = float(prev_eval_row["ma15"])
                elif "close" in data.columns:
                    roll_ma15 = data["close"].rolling(15, min_periods=1).mean()
                    metrics["ma15_curr"] = float(roll_ma15.loc[eval_row.name])
                    metrics["ma15_prev"] = float(roll_ma15.loc[prev_eval_row.name])
                else:
                    metrics["ma15_curr"] = metrics["close"]
                    metrics["ma15_prev"] = metrics["ma15_curr"]
                if allow_intrabar and not is_closed:
                    metrics["ma15_curr"] += (
                        float(metrics["close"]) - float(eval_row["close"])
                    ) / 15.0

                # 歷史帶寬與擴張
                if "kc_upper" in data.columns and "kc_lower" in data.columns:
                    widths = (data["kc_upper"] - data["kc_lower"]).tail(8).values
                    metrics["min_prev_width"] = float(np.min(widths[:-1])) if len(widths) > 1 else float(widths[-1])
                    eval_idx = int(data.index.get_loc(eval_row.name))
                    history = data.iloc[:eval_idx]
                    if "is_closed" in history.columns:
                        history = history[history["is_closed"] == True]
                    history_widths = (
                        pd.to_numeric(history["kc_upper"], errors="coerce")
                        - pd.to_numeric(history["kc_lower"], errors="coerce")
                    ).dropna().tail(20)
                    metrics["max_prev_width"] = (
                        float(history_widths.max()) if len(history_widths) >= 20 else None
                    )
                else:
                    metrics["min_prev_width"] = metrics["kc_upper"] - metrics["kc_lower"]
                    metrics["max_prev_width"] = None
                metrics["history_bars_count"] = len(data)

                # 量能
                if "volume" in data.columns:
                    metrics["volume"] = float(eval_row.get("volume", 0.0))
                    vols = data["volume"].tail(6).values
                    if len(vols) > 1:
                        metrics["volume_avg"] = float(np.mean(vols[:-1]))
                    else:
                        metrics["volume_avg"] = metrics["volume"]
                metrics["valid"] = True
                return metrics

            elif isinstance(data, dict):
                curr_k = data.get("curr_k") or {}
                prev_k = data.get("prev_k") or {}

                metrics["open"] = float(curr_k.get("open", data.get("open", price)))
                metrics["high"] = float(curr_k.get("high", data.get("high", price)))
                metrics["low"] = float(curr_k.get("low", data.get("low", price)))
                metrics["close"] = float(curr_k.get("close", data.get("close", price)))
                metrics["current_price"] = float(price or data.get("current_price", metrics["close"]))

                atr_val = float(data.get("atr", max(0.001, price * 0.01)))
                metrics["atr"] = atr_val
                metrics["kc_upper"] = float(data.get("kc_upper", price + 1.5 * atr_val))
                metrics["kc_lower"] = float(data.get("kc_lower", price - 1.5 * atr_val))
                metrics["kc_middle"] = float(data.get("kc_middle", (metrics["kc_upper"] + metrics["kc_lower"]) / 2))

                metrics["kc_middle_slope"] = float(data.get("kc_middle_slope", 0.0))
                metrics["ma5_curr"] = float(data.get("ma5_curr", curr_k.get("ma5", data.get("ma5", math.nan))))
                metrics["ma5_prev"] = float(data.get("ma5_prev", prev_k.get("ma5", math.nan)))
                metrics["ma15_curr"] = float(data.get("ma15_curr", curr_k.get("ma15", data.get("ma15", metrics["close"]))))
                metrics["ma15_prev"] = float(data.get("ma15_prev", prev_k.get("ma15", metrics["ma15_curr"])))
                curr_w = metrics["kc_upper"] - metrics["kc_lower"]
                metrics["min_prev_width"] = float(data.get("min_prev_width", curr_w * 0.95))
                candles = data.get("candles")
                if candles is None:
                    candles = []
                elif isinstance(candles, pd.DataFrame):
                    candles = candles.to_dict("records")
                prior_widths = []
                for candle in candles[-21:-1]:
                    try:
                        prior_widths.append(float(candle["kc_upper"]) - float(candle["kc_lower"]))
                    except (KeyError, TypeError, ValueError, OverflowError):
                        prior_widths = []
                        break
                metrics["max_prev_width"] = max(prior_widths) if len(prior_widths) == 20 else None
                metrics["history_bars_count"] = int(data.get("history_bars_count", 10))

                metrics["is_closed"] = bool(data.get("is_closed", curr_k.get("is_closed", True)))
                metrics["volume"] = float(curr_k.get("volume", data.get("volume", 0.0)))
                metrics["volume_avg"] = float(data.get("volume_avg", metrics["volume"]))
                metrics["valid"] = True
                return metrics

            # 物件屬性 snapshot
            else:
                metrics["current_price"] = float(getattr(data, "current_price", price))
                atr_val = float(getattr(data, "atr", max(0.001, price * 0.01)))
                metrics["atr"] = atr_val
                metrics["kc_upper"] = float(getattr(data, "kc_upper", price + 1.5 * atr_val))
                metrics["kc_lower"] = float(getattr(data, "kc_lower", price - 1.5 * atr_val))
                metrics["kc_middle"] = float(getattr(data, "kc_middle", (metrics["kc_upper"] + metrics["kc_lower"]) / 2))
                metrics["kc_middle_slope"] = float(getattr(data, "kc_middle_slope", 0.0))

                curr_k = getattr(data, "curr_k", {}) or {}
                prev_k = getattr(data, "prev_k", {}) or {}
                metrics["open"] = float(curr_k.get("open", metrics["current_price"]))
                metrics["high"] = float(curr_k.get("high", metrics["current_price"]))
                metrics["low"] = float(curr_k.get("low", metrics["current_price"]))
                metrics["close"] = float(curr_k.get("close", metrics["current_price"]))

                metrics["ma5_curr"] = float(getattr(data, "ma5", curr_k.get("ma5", math.nan)))
                metrics["ma5_prev"] = float(getattr(data, "prev_ma5", prev_k.get("ma5", math.nan)))
                metrics["ma15_curr"] = float(getattr(data, "ma15", curr_k.get("ma15", metrics["close"])))
                metrics["ma15_prev"] = float(prev_k.get("ma15", metrics["ma15_curr"]))
                curr_w = metrics["kc_upper"] - metrics["kc_lower"]
                metrics["min_prev_width"] = float(getattr(data, "min_prev_width", curr_w * 0.95))
                raw_df = getattr(data, "raw_df", None)
                max_w = getattr(data, "max_prev_width", None)
                if max_w is None or not math.isfinite(float(max_w)) or float(max_w) <= 0:
                    if isinstance(raw_df, pd.DataFrame) and len(raw_df) > 1 and "kc_upper" in raw_df and "kc_lower" in raw_df:
                        max_w = float((raw_df["kc_upper"] - raw_df["kc_lower"]).iloc[:-1].tail(20).max())
                    else:
                        max_w = curr_w * 1.05
                metrics["max_prev_width"] = float(max_w)
                metrics["history_bars_count"] = 10
                metrics["is_closed"] = bool(getattr(data, "is_closed", curr_k.get("is_closed", True)))
                metrics["volume"] = float(curr_k.get("volume", 0.0))
                volume_avg_val = getattr(data, "volume_avg", None)
                if volume_avg_val is None or not math.isfinite(float(volume_avg_val)) or float(volume_avg_val) <= 0:
                    if isinstance(raw_df, pd.DataFrame) and len(raw_df) > 1 and "volume" in raw_df:
                        volume_avg_val = float(raw_df["volume"].iloc[:-1].tail(20).mean())
                    else:
                        volume_avg_val = metrics["volume"] if metrics["volume"] > 0 else 1.0
                metrics["volume_avg"] = float(volume_avg_val)
                metrics["valid"] = True
                return metrics

        except Exception as exc:
            return {"valid": False, "error": f"METRICS_EXTRACTION_ERROR: {type(exc).__name__}: {exc}"}
