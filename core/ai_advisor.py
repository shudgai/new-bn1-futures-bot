import asyncio
import json
import math
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional


MARKET_REGIME_MAX_AGE_SECONDS = 180


def _compute_slope_label(frame_1m: Any, col_candidates: tuple[str, ...]) -> str:
    """Compare recent 3 candles of an indicator column to classify slope as UP / DOWN / FLAT."""
    if not (hasattr(frame_1m, "empty") and not frame_1m.empty) or len(frame_1m) < 3:
        return "FLAT"
    col_name = next((c for c in col_candidates if c in frame_1m.columns), None)
    if col_name is None:
        return "FLAT"
    try:
        vals = [float(v) for v in frame_1m[col_name].iloc[-3:].tolist()]
    except (TypeError, ValueError):
        return "FLAT"
    if any(not math.isfinite(v) for v in vals):
        return "FLAT"
    v_prev2, v_prev1, v_curr = vals[0], vals[1], vals[2]
    if v_curr > v_prev1 and v_curr > v_prev2:
        return "UP"
    if v_curr < v_prev1 and v_curr < v_prev2:
        return "DOWN"
    return "FLAT"


def compute_market_metrics_for_qwen(
    frame_1m: Any,
    last_closed_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute volume_ratio, bars_since_last_close, cooldown_active, and 3-bar slopes for Qwen prompt input."""
    volume_ratio = 1.0
    bars_since_last_close = 999
    cooldown_active = False
    candle_ts: Optional[int] = None

    if hasattr(frame_1m, "empty") and not frame_1m.empty:
        # ⚠️ 關鍵防護：優先傳入已收盤上一根 K 線 (iloc[-2]) 作為 closed_candle，避免盤中跳動或影線未定型誤判
        last_row = frame_1m.iloc[-2] if len(frame_1m) >= 2 else frame_1m.iloc[-1]
        if "timestamp" in frame_1m.columns:
            try:
                candle_ts = int(float(last_row.get("timestamp") or 0))
            except (TypeError, ValueError):
                candle_ts = None
        c_vol = float(last_row.get("volume") or 0.0)
        v_ma20 = float(last_row.get("vol_ma_20") or 0.0)
        if v_ma20 > 0:
            volume_ratio = round(c_vol / v_ma20, 2)

        if last_closed_ts is not None and last_closed_ts > 0:
            closed_ts_ms = last_closed_ts * 1000.0 if last_closed_ts < 1e11 else last_closed_ts
            if "timestamp" in frame_1m.columns:
                bars_since_last_close = int((frame_1m["timestamp"] > closed_ts_ms).sum())
            else:
                elapsed = max(0.0, time.time() - (closed_ts_ms / 1000.0))
                bars_since_last_close = int(elapsed // 60)
            cooldown_active = bool(bars_since_last_close < 2)

    kc_upper_slope = _compute_slope_label(frame_1m, ("kc_upper", "KC_UPPER"))
    kc_mid_slope = _compute_slope_label(frame_1m, ("kc_middle", "kc_mid", "KC_MID", "ema20"))
    kc_lower_slope = _compute_slope_label(frame_1m, ("kc_lower", "KC_LOWER"))
    ma5_slope = _compute_slope_label(frame_1m, ("ma5", "MA5"))
    ma15_slope = _compute_slope_label(frame_1m, ("ma15", "MA15"))

    five_slopes = [kc_upper_slope, kc_mid_slope, kc_lower_slope, ma5_slope, ma15_slope]
    if all(s == "UP" for s in five_slopes):
        five_lines_alignment = "ALL_UP"
    elif all(s == "DOWN" for s in five_slopes):
        five_lines_alignment = "ALL_DOWN"
    else:
        five_lines_alignment = "MIXED"

    closed_close = float(last_row.get("close", 0.0)) if hasattr(frame_1m, "empty") and not frame_1m.empty else 0.0
    closed_high = float(last_row.get("high", 0.0)) if hasattr(frame_1m, "empty") and not frame_1m.empty else 0.0
    closed_low = float(last_row.get("low", 0.0)) if hasattr(frame_1m, "empty") and not frame_1m.empty else 0.0
    closed_mid = float(last_row.get("kc_middle", 0.0)) if hasattr(frame_1m, "empty") and not frame_1m.empty else 0.0
    closed_ma15 = float(last_row.get("ma15", 0.0)) if hasattr(frame_1m, "empty") and not frame_1m.empty else 0.0
    if closed_close > closed_mid:
        candle_body_vs_midband = "ABOVE"
    elif closed_close < closed_mid:
        candle_body_vs_midband = "BELOW"
    else:
        candle_body_vs_midband = "WICK_TOUCH_ONLY"

    return {
        "volume_ratio": volume_ratio,
        "bars_since_last_close": bars_since_last_close,
        "cooldown_active": cooldown_active,
        "candle_ts": candle_ts,
        "kc_upper_slope": kc_upper_slope,
        "kc_mid_slope": kc_mid_slope,
        "kc_lower_slope": kc_lower_slope,
        "ma5_slope": ma5_slope,
        "ma15_slope": ma15_slope,
        "five_lines_alignment": five_lines_alignment,
        "candle_body_vs_midband": candle_body_vs_midband,
        "closed_candle": {
            "close": closed_close,
            "high": closed_high,
            "low": closed_low,
            "kc_middle": closed_mid,
            "ma15": closed_ma15,
        },
    }


def get_qwen_trading_engine_prompt() -> str:
    """Load latest full prompt from prompts/qwen_trading_engine.md if available."""
    prompt_file = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "prompts",
        "qwen_trading_engine.md",
    )
    if os.path.exists(prompt_file):
        try:
            with open(prompt_file, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    return content
        except Exception:
            pass
    return (
        "只使用已收盤K線：NONE時5M收盤站上/跌破EMA7且斜率達標，3M與1M KC中軌斜率同向才評估開倉；"
        "LONG只在已收盤1M KC中軌向下且5M收盤跌破EMA7時CLOSE_LONG，"
        "SHORT只在已收盤1M KC中軌向上且5M收盤站上EMA7時CLOSE_SHORT。"
        "持平不算轉向；不可用MA、影線、外軌或即時K線平倉。"
        "缺資料時持倉輸出HOLD、空手輸出WAIT。只輸出JSON："
        '{"action":"OPEN_LONG|OPEN_SHORT|CLOSE_LONG|CLOSE_SHORT|HOLD|WAIT",'
        '"reason":"8字以內"}'
    )


def _closed_kc_candle_payload(frame: Any, *, limit: int = 2) -> list[dict]:
    from core.services.candle_data import closed_entry_candles

    closed = closed_entry_candles(frame)
    required = {"timestamp", "open", "high", "low", "close", "kc_middle"}
    if len(closed) < limit or not required.issubset(closed.columns):
        return []
    rows = []
    for _, row in closed.iloc[-limit:].iterrows():
        values = {}
        for key in ("open", "high", "low", "close", "kc_middle", "timestamp"):
            try:
                value = float(row[key])
            except (TypeError, ValueError, OverflowError):
                return []
            if not math.isfinite(value):
                return []
            values[key] = int(value) if key == "timestamp" else round(value, 12)
        if (
            min(values["open"], values["high"], values["low"], values["close"]) <= 0
            or values["high"] < max(values["open"], values["close"])
            or values["low"] > min(values["open"], values["close"])
            or values["high"] <= values["low"]
            or values["kc_middle"] <= 0
        ):
            return []
        rows.append(values)
    return rows


class LocalAIAdvisor:
    """llama.cpp OpenAI-compatible advisor. It may rank symbols, never place orders."""

    def __init__(
        self,
        url: str,
        enabled: bool = True,
        timeout: float = 20.0,
        request_fn: Optional[Callable] = None,
    ):
        self.url = url
        self.enabled = enabled
        self.timeout = timeout
        self.request_fn = request_fn or self._request
        self.last_status = "disabled" if not enabled else "not_called"
        self.last_error = ""
        self.last_summary = ""
        self.last_model = ""
        self.last_history_status = "disabled" if not enabled else "not_called"
        self.last_history_error = ""
        self.last_history_model = ""
        self.last_history_summary = ""
        self._market_regimes: Dict[str, dict] = {}
        self.last_action_candle_ts: Dict[str, int] = {}
        self._last_close_candle_ts: Dict[str, int] = {}
        self._last_closed_side: Dict[str, str] = {}
        self._wave_re_entry_counts: Dict[str, int] = {}
        self._wave_kc_slopes: Dict[str, str] = {}
        self._last_open_candle_ts: Dict[str, int] = {}

    def _request(self, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def _extract_json(content: str) -> dict:
        content = (content or "").strip()
        if content.startswith("```"):
            content = content.replace("```json", "", 1).replace("```", "").strip()
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            start = content.find("{")
            if start < 0:
                raise
            parsed, _ = json.JSONDecoder().raw_decode(content[start:])
            return parsed

    def set_market_regime_unavailable(self, symbol: str, error: str) -> None:
        self._market_regimes[symbol] = {
            "state": "UNKNOWN",
            "status": "unavailable",
            "updated_at": time.time(),
            "error": str(error)[:300],
            "model": "",
        }

    async def analyze_market_regime(self, symbol: str, candles) -> dict:
        """Classify one symbol's 30 completed 1-minute candles; never place orders."""
        self.set_market_regime_unavailable(symbol, "analysis_pending")
        if not self.enabled:
            self.set_market_regime_unavailable(symbol, "advisor_disabled")
            return self.market_regime_status()[symbol]

        if candles is None or len(candles) != 30:
            self.set_market_regime_unavailable(symbol, "expected_30_completed_candles")
            return self.market_regime_status()[symbol]

        compact_candles = []
        try:
            for candle in candles:
                if isinstance(candle, dict):
                    item = candle
                else:
                    item = candle.to_dict()
                closed = item.get("is_closed", True)
                if not (closed is True or (
                    type(closed).__name__ == "bool_" and bool(closed)
                )):
                    raise ValueError("market_regime_requires_completed_candles")
                values = {
                    key: float(item[key])
                    for key in ("open", "high", "low", "close", "volume")
                }
                timestamp = float(item["timestamp"])
                if (not math.isfinite(timestamp)
                        or not all(math.isfinite(value) for value in values.values())
                        or min(values["open"], values["high"], values["low"], values["close"]) <= 0
                        or values["volume"] < 0
                        or values["high"] < max(values["open"], values["close"])
                        or values["low"] > min(values["open"], values["close"])
                        or values["high"] <= values["low"]):
                    raise ValueError("invalid_completed_candle")
                compact_candles.append({
                    "timestamp": int(timestamp),
                    **{key: round(value, 12) for key, value in values.items()},
                })
            stamps = [item["timestamp"] for item in compact_candles]
            if any(second - first != 60_000 for first, second in zip(stamps, stamps[1:])):
                raise ValueError("completed_candles_must_be_contiguous_1m")
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            self.set_market_regime_unavailable(symbol, f"{type(exc).__name__}: {exc}")
            return self.market_regime_status()[symbol]

        payload = {
            "model": "local",
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Classify the supplied single-symbol sequence of completed 1-minute "
                        "candles as exactly CHOPPY or TRENDING. Use directional progress, "
                        "overlap and consistency in these candles only. "
                        "Enforce MTF MA3/MA15 rules when explaining reason: "
                        "(1) 大週期優先：先確認大週期均線方向，若為空頭則狀態為「大週期熊市 - 尋找高空點」，若為多頭則為「大週期牛市 - 尋找低多點」；"
                        "(2) 禁止逆勢開倉：大週期為空頭時，即使小週期 MA3 金叉 MA15，嚴格禁止發出 LONG 或平空開多；大週期為多頭時，即使小週期 MA3 死叉 MA15，嚴格禁止發出 SHORT 或平多開空；"
                        "(3) 訊號定義：大週期熊市中小週期 MA3 > MA15 僅為「反彈高點準備區 (WAIT_REBOUND)」，需等待 MA3 再次死叉 MA15 才發出 SHORT；大週期牛市中小週期 MA3 < MA15 僅為「回檔低點準備區 (WAIT_PULLBACK)」。"
                        "Do not predict price, recommend a trade, choose a side, or infer missing data. Return one "
                        "JSON object with regime and a brief reason."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "task": "classify_market_regime",
                            "symbol": symbol,
                            "timeframe": "1m",
                            "candles": compact_candles,
                            "schema": {
                                "regime": "CHOPPY or TRENDING",
                                "reason": "brief explanation",
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            "temperature": 0,
            "max_tokens": 256,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(self.request_fn, payload),
                timeout=self.timeout + 2.0,
            )
            message = response["choices"][0]["message"]
            content = message.get("content") or message.get("reasoning_content", "")
            parsed = self._extract_json(content)
            state = parsed.get("regime")
            if state not in ("CHOPPY", "TRENDING"):
                raise ValueError("AI returned an unsupported market regime")
            self._market_regimes[symbol] = {
                "state": state,
                "status": "ok",
                "updated_at": time.time(),
                "error": "",
                "model": str(response.get("model", "")),
                "reason": str(parsed.get("reason", ""))[:300],
            }
        except (
            asyncio.TimeoutError,
            urllib.error.URLError,
            AttributeError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            self.set_market_regime_unavailable(symbol, f"{type(exc).__name__}: {exc}")
        return dict(self._market_regimes[symbol])

    def market_regime_for(self, symbol: str) -> str:
        """Return only a fresh, successfully classified regime; otherwise fail closed.

        When the advisor is disabled (self.enabled is False), there is no AI opinion
        available.  Treat this as TRENDING (passthrough) so that the technical-indicator
        HTF gates alone decide entry eligibility — the AI regime gate must not veto.
        When the advisor is enabled but the regime is stale / unavailable, fail closed
        with UNKNOWN so that the pipeline can apply the normal chop lockout.
        """
        if not self.enabled:
            return "TRENDING"
        result = self._market_regimes.get(symbol)
        if not result or result.get("status") != "ok":
            return "UNKNOWN"
        age = time.time() - float(result.get("updated_at", 0.0))
        if age < 0 or age > MARKET_REGIME_MAX_AGE_SECONDS:
            return "UNKNOWN"
        return result["state"]

    def market_regime_status(self) -> Dict[str, dict]:
        return {symbol: dict(result) for symbol, result in self._market_regimes.items()}

    def clear_market_regimes(self) -> None:
        self._market_regimes.clear()

    async def evaluate_trading_decision(
        self,
        symbol: str,
        macro_trend: str,
        position_status: str,
        entry_price: float,
        current_price: float,
        highest_profit_margin: float,
        current_ma3: float,
        current_ma15: float,
        timeframe: str = "15m",
        ma3_slope: float = 0.0,
        volume_ratio: float = 1.0,
        bars_since_last_close: Optional[int] = None,
        cooldown_active: Optional[bool] = None,
        frame_1m: Any = None,
        frame_3m: Any = None,
        position_opened_at: Optional[float] = None,
        last_closed_at: Optional[float] = None,
        use_engine_prompt: Optional[bool] = None,
        ma5_slope: Optional[str] = None,
        kc_mid_slope: Optional[str] = None,
        ma15_slope: Optional[str] = None,
        max_favorable_price: Optional[float] = None,
        holding_hours: Optional[float] = None,
        re_entry_count_in_wave: Optional[int] = None,
    ) -> dict:
        """AI 決策引擎：依據 MSB 結構破位、強勢通道續抱與三重一票否決發出極速決策指令"""
        from core.services.lobster_5m_policy import (
            _resolve_closed_3m_frame,
            evaluate_lobster_3m1m_entry,
            lobster_5m_ema7_1m_midline_exit_evidence,
            lobster_5m_policy_enabled,
        )
        lobster_policy = lobster_5m_policy_enabled(symbol)
        lobster_decision = None
        lobster_payload = None
        if lobster_policy:
            if frame_3m is None and isinstance(getattr(frame_1m, "attrs", None), dict):
                frame_3m = frame_1m.attrs.get("df_3m")
            frame_5m = (
                frame_1m.attrs.get("df_5m")
                if isinstance(getattr(frame_1m, "attrs", None), dict)
                else None
            )
            try:
                resolved_3m = _resolve_closed_3m_frame(frame_1m, frame_3m)
                candles_1m = _closed_kc_candle_payload(frame_1m)
                candles_3m = _closed_kc_candle_payload(resolved_3m)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
                resolved_3m = None
                candles_1m = []
                candles_3m = []
            lobster_payload = {
                "policy": "closed_5m_ema7_slope_and_3m_1m_kc_midline_alignment",
                "closed_1m_candles": candles_1m,
                "closed_3m_candles": candles_3m,
            }
            if str(position_status or "").upper() == "LONG":
                entry_stamp = position_opened_at
                if entry_stamp is None:
                    entry_stamp = self._last_open_candle_ts.get(symbol)
                close_ev = None
                if entry_stamp is not None:
                    close_ev = lobster_5m_ema7_1m_midline_exit_evidence(
                        frame_1m, "LONG",
                        position={"open_timestamp_ms": entry_stamp},
                        frame_5m=frame_5m,
                    )
                lobster_decision = (
                    ("CLOSE_LONG", "5m收線跌破EMA7且1m中軌向下", close_ev)
                    if close_ev else ("HOLD", "5m EMA7或1m中軌狀態尚未確認", None)
                )
            elif str(position_status or "").upper() == "SHORT":
                entry_stamp = position_opened_at
                if entry_stamp is None:
                    entry_stamp = self._last_open_candle_ts.get(symbol)
                close_ev = None
                if entry_stamp is not None:
                    close_ev = lobster_5m_ema7_1m_midline_exit_evidence(
                        frame_1m, "SHORT",
                        position={"open_timestamp_ms": entry_stamp},
                        frame_5m=frame_5m,
                    )
                lobster_decision = (
                    ("CLOSE_SHORT", "5m收線站上EMA7且1m中軌向上", close_ev)
                    if close_ev else ("HOLD", "5m EMA7或1m中軌狀態尚未確認", None)
                )
            else:
                entry_side, entry_reason, entry_evidence = evaluate_lobster_3m1m_entry(
                    frame_1m, resolved_3m, current_price,
                    frame_5m=frame_5m, symbol=symbol,
                )
                lobster_decision = (
                    ("OPEN_LONG", "5M EMA7斜率與3M/1M中軌共振向上", entry_evidence)
                    if entry_side == "LONG" else
                    ("OPEN_SHORT", "5M EMA7斜率與3M/1M中軌共振向下", entry_evidence)
                    if entry_side == "SHORT" else
                    ("WAIT", "5M EMA7/3M/1M KC進場條件未同時成立", entry_evidence or {"blocked": entry_reason})
                )
            lobster_payload["deterministic_decision"] = {
                "action": lobster_decision[0],
                "reason": lobster_decision[1],
                "evidence": lobster_decision[2] or {},
            }

        status_label = "大週期牛市 (順勢做多)" if str(macro_trend).upper() in ("BULLISH", "BULL", "LONG", "UP") else "大週期熊市 (順勢做空)"
        is_bull = "牛市" in status_label or str(macro_trend).upper() in ("BULLISH", "BULL", "LONG", "UP")
        is_bear = not is_bull

        candle_ts: Optional[int] = None
        kc_upper_slope = "FLAT"
        kc_lower_slope = "FLAT"
        five_lines_alignment = "MIXED"
        candle_body_vs_midband = "WICK_TOUCH_ONLY"
        closed_candle: Optional[Dict[str, float]] = None
        if frame_1m is not None or last_closed_at is not None:
            metrics = compute_market_metrics_for_qwen(frame_1m, last_closed_at)
            if volume_ratio == 1.0 and metrics["volume_ratio"] != 1.0:
                volume_ratio = metrics["volume_ratio"]
            if bars_since_last_close is None and metrics["bars_since_last_close"] != 999:
                bars_since_last_close = metrics["bars_since_last_close"]
            if cooldown_active is None:
                cooldown_active = metrics["cooldown_active"]
            candle_ts = metrics.get("candle_ts")
            kc_upper_slope = metrics.get("kc_upper_slope", "FLAT")
            kc_lower_slope = metrics.get("kc_lower_slope", "FLAT")
            five_lines_alignment = metrics.get("five_lines_alignment", "MIXED")
            candle_body_vs_midband = metrics.get("candle_body_vs_midband", "WICK_TOUCH_ONLY")
            closed_candle = metrics.get("closed_candle")
            if ma5_slope is None:
                ma5_slope = metrics.get("ma5_slope", "FLAT")
            if kc_mid_slope is None:
                kc_mid_slope = metrics.get("kc_mid_slope", "FLAT")
            if ma15_slope is None:
                ma15_slope = metrics.get("ma15_slope", "FLAT")
        ma5_slope = ma5_slope or "FLAT"
        kc_mid_slope = kc_mid_slope or "FLAT"
        ma15_slope = ma15_slope or "FLAT"

        # 管理同一單邊波段（KC中軌未變向）之趨勢延續接回計數
        prev_wave_slope = self._wave_kc_slopes.get(symbol, "FLAT")
        if kc_mid_slope != prev_wave_slope or kc_mid_slope == "FLAT":
            self._wave_re_entry_counts[symbol] = 0
            self._wave_kc_slopes[symbol] = kc_mid_slope
        current_re_entry_count = self._wave_re_entry_counts.get(symbol, 0)

        if cooldown_active is None:
            if bars_since_last_close is not None:
                cooldown_active = bool(bars_since_last_close < 2)
            else:
                cooldown_active = False

        if not self.enabled and lobster_policy:
            action, reason, evidence = lobster_decision
            return {
                "macro_trend": str(macro_trend),
                "status_label": status_label,
                "position_state": position_status,
                "cycle_status": "5M EMA7 + 3M/1M KC closed",
                "candle_position": "confirmed closed candles only",
                "risk_check": "lobster deterministic policy",
                "action": action,
                "reason": reason,
                "summary": reason,
                "evidence": evidence or {},
            }

        if not self.enabled:
            action = "HOLD"
            reason = "保持觀望與強勢通道續抱"

            if cooldown_active and position_status in ("NONE", "FLAT"):
                action = "HOLD"
                reason = f"平倉冷卻中 (距離上次平倉已過 {bars_since_last_close if bars_since_last_close is not None else 0} 根 1M K 線 < 3 根)，嚴禁開新倉！"
            elif position_status == "LONG":
                # 唯一平倉標準：單根收盤價跌破 MA15 且 MA3 斜率明確轉負
                if current_price < current_ma15 and ma3_slope < 0:
                    action = "CLOSE_LONG"
                    reason = "單根 K 棒實體跌破 MA15 且 MA3 斜率明確轉負，平多離場！"
                else:
                    action = "HOLD"
                    reason = "價格與 MA3 運行於 KC 上半通道，全面廢除中軌與峰谷預測平倉，強勢續抱 (HOLD) 讓利潤奔跑！"
            elif position_status == "SHORT":
                # 唯一平倉標準：單根收盤價突破 MA15 且 MA3 斜率明確轉正
                if current_price > current_ma15 and ma3_slope > 0:
                    action = "CLOSE_SHORT"
                    reason = "單根 K 棒實體突破 MA15 且 MA3 斜率明確轉正，平空離場！"
                else:
                    action = "HOLD"
                    reason = "價格與 MA3 運行於 KC 下半通道，全面廢除中軌與峰谷預測平倉，強勢續抱 (HOLD) 抱緊空單！"
            elif position_status in ("NONE", "FLAT"):
                trend_flip_long = (
                    is_bull
                    and candle_body_vs_midband == "ABOVE"
                    and ma3_slope > 0
                    and (bars_since_last_close is None or bars_since_last_close >= 1)
                )
                trend_flip_short = (
                    is_bear
                    and candle_body_vs_midband == "BELOW"
                    and ma3_slope < 0
                    and (bars_since_last_close is None or bars_since_last_close >= 1)
                )
                if is_bull:
                    # 做多：滿足常態均線排列 OR 符合雙向轉折破位豁免
                    if trend_flip_long:
                        action = "OPEN_LONG"
                        reason = "TREND_FLIP_EXEMPT: 大週期明確翻多且收盤強勢站上中軌，優先順勢開多！"
                    elif current_ma3 < current_ma15 or ma3_slope <= 0:
                        action = "HOLD"
                        reason = "大週期牛市中，觸發開多三重否決 (MA3<MA15 或 MA3斜率<=0)，禁止追高/接飛刀！"
                    elif current_price > current_ma15:
                        action = "OPEN_LONG"
                        reason = "大週期牛市，單根 K 棒實體突破 MA15 且動能充足，授權開多！"
                elif is_bear:
                    # 做空：滿足常態均線排列 OR 符合雙向轉折破位豁免
                    if trend_flip_short:
                        action = "OPEN_SHORT"
                        reason = "TREND_FLIP_EXEMPT: 大週期明確翻空且收盤強勢跌破中軌，優先順勢開空！"
                    elif current_ma3 > current_ma15 or ma3_slope >= 0:
                        action = "HOLD"
                        reason = "大週期熊市中，觸發開空三重否決 (MA3>MA15 或 MA3斜率>=0)，禁止阿呆谷開空！"
                    elif current_price < current_ma15:
                        action = "OPEN_SHORT"
                        reason = "大週期熊市，單根 K 棒實體跌破 MA15 且動能向下，授權開空！"

            _cycle_default = f"5M={kc_mid_slope} | HTF={macro_trend}"
            _candle_default = f"candle_body_vs_midband={candle_body_vs_midband}"
            _risk_default = (
                f"pos={position_status} cooldown={bool(cooldown_active)} "
                f"bars_since_close={bars_since_last_close}"
            )
            return {
                "macro_trend": "BULLISH" if is_bull else "BEARISH",
                "status_label": status_label,
                "position_state": position_status,
                "cycle_status": _cycle_default,
                "candle_position": _candle_default,
                "risk_check": _risk_default,
                "ma3_slope": ma3_slope,
                "action": action,
                "reason": reason,
                "summary": reason,
            }

        system_content = get_qwen_trading_engine_prompt()
        decision_input = {
            "task": "evaluate_trading_decision",
            "symbol": symbol,
            "timeframe": timeframe,
            "htf_trend": str(macro_trend).upper(),
            "macro_trend": macro_trend,
            "position_status": position_status,
            "entry_price": float(entry_price or 0.0),
            "current_price": float(current_price or 0.0),
            "max_favorable_price": float(
                max_favorable_price if max_favorable_price is not None else current_price
            ),
            "holding_hours": float(holding_hours or 0.0),
            "highest_profit_margin": highest_profit_margin,
            "current_ma3": current_ma3,
            "current_ma15": current_ma15,
            "ma3_slope": ma3_slope,
            "ma5_slope": ma5_slope,
            "kc_upper_slope": kc_upper_slope,
            "kc_mid_slope": kc_mid_slope,
            "kc_lower_slope": kc_lower_slope,
            "ma15_slope": ma15_slope,
            "five_lines_alignment": five_lines_alignment,
            "candle_body_vs_midband": candle_body_vs_midband,
            "closed_candle": closed_candle,
            "re_entry_count_in_wave": int(
                re_entry_count_in_wave
                if re_entry_count_in_wave is not None
                else current_re_entry_count
            ),
            "volume_ratio": round(float(volume_ratio), 2),
            "bars_since_last_close": bars_since_last_close,
            "cooldown_active": bool(cooldown_active),
        }
        if lobster_policy:
            decision_input = {
                key: value
                for key, value in decision_input.items()
                if key in {
                    "task", "symbol", "position_status", "entry_price",
                    "current_price",
                }
            }
            decision_input.update(lobster_payload or {})
        payload = {
            "model": "local",
            "messages": [
                {
                    "role": "system",
                    "content": system_content,
                },
                {
                    "role": "user",
                    "content": json.dumps(decision_input, ensure_ascii=False),
                },
            ],
            "temperature": 0,
            "max_tokens": 256,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(self.request_fn, payload),
                timeout=self.timeout + 2.0,
            )
            message = response["choices"][0]["message"]
            content = message.get("content") or message.get("reasoning_content", "")
            parsed = self._extract_json(content)
            sig_type = str(parsed.get("signal_type") or parsed.get("entry_type") or "NONE")
            allowed_actions = {
                "OPEN_LONG", "OPEN_SHORT",
                "CLOSE_LONG", "CLOSE_SHORT",
                "CLOSE_LONG_AND_OPEN_SHORT", "CLOSE_SHORT_AND_OPEN_LONG",
                "HOLD", "WAIT",
            }
            raw_action = str(parsed.get("action", "HOLD")).upper().strip()
            action = raw_action if raw_action in allowed_actions else "HOLD"
            exit_trigger_reason = str(parsed.get("exit_trigger_reason", ""))
            is_waterfall_or_surge = bool(parsed.get("is_waterfall_or_surge", False)) or ("貫穿" in exit_trigger_reason)
            re_entry_triggered = bool(parsed.get("re_entry_triggered", False))
            if re_entry_triggered and action in ("OPEN_LONG", "OPEN_SHORT"):
                self._wave_re_entry_counts[symbol] = current_re_entry_count + 1
            is_reverse_action = action in ("CLOSE_LONG_AND_OPEN_SHORT", "CLOSE_SHORT_AND_OPEN_LONG")
            reason = str(
                parsed.get("reason") or parsed.get("summary") or exit_trigger_reason or ""
            )[:300]
            if lobster_policy:
                action, reason, _evidence = lobster_decision
                re_entry_triggered = False
                is_waterfall_or_surge = False
                is_reverse_action = False
            cycle_status = str(
                parsed.get("cycle_status")
                or f"5M={parsed.get('five_minute_midline', kc_mid_slope)} | 15M={parsed.get('fifteen_minute_midline', macro_trend)}"
            )
            candle_position = str(
                parsed.get("candle_position")
                or f"setup={parsed.get('entry_setup', sig_type)} color={parsed.get('candle_color', 'UNKNOWN')} pos={candle_body_vs_midband}"
            )
            risk_check = str(
                parsed.get("risk_check")
                or f"pos={parsed.get('position_state', position_status)} code={parsed.get('reason_code', 'NONE')} cooldown={bool(cooldown_active)}"
            )

            # 單根 K 線動作鎖 (last_action_candle_ts) 與平倉後 2 根 K 線同向冷卻期
            if candle_ts is not None and action != "HOLD" and not is_waterfall_or_surge and not is_reverse_action:
                if self.last_action_candle_ts.get(symbol) == candle_ts:
                    action = "HOLD"
                    reason = f"單根 K 線動作鎖定 ({candle_ts})，防止同根重複下單"
                elif action in ("OPEN_LONG", "OPEN_SHORT") and not lobster_policy:
                    target_side = "LONG" if action == "OPEN_LONG" else "SHORT"
                    last_close_ts = self._last_close_candle_ts.get(symbol)
                    # 配合趨勢延續再進場：僅鎖定平倉當根 K 線 (1 根)，允許回踩結束後次根迅速順勢接回
                    if (
                        self._last_closed_side.get(symbol) == target_side
                        and last_close_ts is not None
                        and (candle_ts - last_close_ts) < 1 * 60_000
                    ):
                        action = "HOLD"
                        reason = f"平倉當根 K 線冷卻中，等待次根回踩確認順勢接回 ({action})"

            if candle_ts is not None and action != "HOLD":
                self.last_action_candle_ts[symbol] = candle_ts
                if action in (
                    "CLOSE_LONG", "CLOSE_SHORT",
                    "CLOSE_LONG_AND_OPEN_SHORT", "CLOSE_SHORT_AND_OPEN_LONG",
                ):
                    self._last_close_candle_ts[symbol] = candle_ts
                    self._last_closed_side[symbol] = "LONG" if action.startswith("CLOSE_LONG") else "SHORT"
                elif lobster_policy and action in ("OPEN_LONG", "OPEN_SHORT"):
                    self._last_open_candle_ts[symbol] = candle_ts

            return {
                "macro_trend": str(parsed.get("macro_trend", macro_trend)),
                "htf_trend": str(parsed.get("htf_trend", macro_trend)),
                "status_label": str(parsed.get("status_label", status_label)),
                "position_state": str(parsed.get("position_state", position_status)),
                "five_minute_midline": str(parsed.get("five_minute_midline", kc_mid_slope)),
                "fifteen_minute_midline": str(parsed.get("fifteen_minute_midline", macro_trend)),
                "candle_color": str(parsed.get("candle_color", "UNKNOWN")),
                "entry_setup": str(parsed.get("entry_setup", sig_type)),
                "cycle_status": cycle_status,
                "candle_position": candle_position,
                "risk_check": risk_check,
                "reason_code": str(parsed.get("reason_code", "NONE")),
                "close_ratio": float(parsed.get("close_ratio", 1.0) or 1.0),
                "is_waterfall_or_surge": is_waterfall_or_surge,
                "is_wick_washout_delay": bool(parsed.get("is_wick_washout_delay", False)),
                "price_vs_dual_lines": str(parsed.get("price_vs_dual_lines", "BETWEEN")),
                "ma3_slope": float(parsed.get("ma3_slope", ma3_slope)),
                "ma5_slope": str(parsed.get("ma5_slope", ma5_slope)),
                "kc_mid_slope": str(parsed.get("kc_mid_slope", kc_mid_slope)),
                "ma15_slope": str(parsed.get("ma15_slope", ma15_slope)),
                "regime": str(parsed.get("regime", "CONSOLIDATION" if kc_mid_slope == "FLAT" else ("UPTREND" if kc_mid_slope == "UP" else "DOWNTREND"))),
                "re_entry_triggered": re_entry_triggered,
                "re_entry_count_in_wave": int(parsed.get("re_entry_count_in_wave", self._wave_re_entry_counts.get(symbol, 0))),
                "take_profit_reason": str(parsed.get("take_profit_reason", "NONE")),
                "action": action,
                "entry_type": sig_type,
                "signal_type": sig_type,
                "confidence": int(parsed.get("confidence", 0) if str(parsed.get("confidence", "")).isdigit() else 0),
                "reason": reason,
                "summary": reason,
            }
        except Exception as exc:
            return {
                "macro_trend": macro_trend,
                "status_label": status_label,
                "position_state": position_status,
                "cycle_status": f"5M={kc_mid_slope} | HTF={macro_trend}",
                "candle_position": f"candle_body_vs_midband={candle_body_vs_midband}",
                "risk_check": f"pos={position_status} fallback={type(exc).__name__}",
                "ma3_slope": ma3_slope,
                "action": "HOLD",
                "reason": f"AI fallback ({type(exc).__name__}): 保持觀望，維持強勢通道續抱",
                "summary": f"AI fallback ({type(exc).__name__}): 保持觀望，維持強勢通道續抱",
            }

    @staticmethod
    async def execute_compound_reverse_action(
        action: str,
        close_fn: Callable[[], Any],
        open_fn: Callable[[str], Any],
    ) -> Dict[str, Any]:
        """Execute CLOSE_LONG_AND_OPEN_SHORT or CLOSE_SHORT_AND_OPEN_LONG:
        1. Market close current position
        2. Wait 0.5s for margin release
        3. Market open reverse position
        """
        if action == "CLOSE_LONG_AND_OPEN_SHORT":
            target_side = "SHORT"
        elif action == "CLOSE_SHORT_AND_OPEN_LONG":
            target_side = "LONG"
        else:
            raise ValueError(f"Unsupported compound reverse action: {action}")

        close_res = close_fn()
        if asyncio.iscoroutine(close_res):
            close_res = await close_res
        await asyncio.sleep(0.5)
        open_res = open_fn(target_side)
        if asyncio.iscoroutine(open_res):
            open_res = await open_res
        return {"action": action, "close_result": close_res, "open_result": open_res}

    async def rank_symbols(self, metrics: List[dict]) -> List[str]:
        if not self.enabled:
            return []

        compact_metrics = [
            {
                "symbol": item["symbol"],
                "quant_score": round(item["quant_score"], 4),
                "trades": item["trades"],
                "avg_pnl": round(item["avg_pnl"], 4),
                "win_rate": round(item["win_rate"], 3),
                "stop_rate": round(item["stop_rate"], 3),
                "quote_volume": round(item["quote_volume"], 2),
                "change_pct": round(item["change_pct"], 3),
            }
            for item in metrics
        ]
        payload = {
            "model": "local",
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a conservative crypto futures screening assistant. "
                        "Rank only the supplied symbols for suitability to a 5m "
                        "SuperTrend + Keltner breakout strategy. Prefer liquidity, "
                        "stable positive history and moderate movement; penalize high "
                        "stop-loss rate. Do not propose trades, direction or leverage. "
                        "Return exactly one JSON object."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "task": "rank_symbols",
                            "metrics": compact_metrics,
                            "schema": {
                                "ranked_symbols": ["SYMBOL/USDT"],
                                "summary": "short Traditional Chinese explanation",
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            "temperature": 0,
            "max_tokens": 768,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(self.request_fn, payload),
                timeout=self.timeout + 2.0,
            )
            self.last_model = str(response.get("model", ""))
            message = response["choices"][0]["message"]
            content = message.get("content") or message.get("reasoning_content", "")
            parsed = self._extract_json(content)
            allowed = {item["symbol"] for item in metrics}
            ranked = []
            for symbol in parsed.get("ranked_symbols", []):
                if symbol in allowed and symbol not in ranked:
                    ranked.append(symbol)
            if not ranked:
                raise ValueError("AI 未回傳有效 ranked_symbols")
            self.last_status = "ok"
            self.last_error = ""
            self.last_summary = str(parsed.get("summary", ""))[:300]
            return ranked
        except (
            asyncio.TimeoutError,
            urllib.error.URLError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            self.last_status = "fallback"
            self.last_error = f"{type(exc).__name__}: {exc}"[:300]
            self.last_summary = ""
            return []

    async def analyze_trade_history(self, history: dict) -> dict:
        """分析去識別化交易紀錄；只提供建議，不得直接改參數或下單。"""
        if not self.enabled:
            return {}

        payload = {
            "model": "local",
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a conservative crypto futures performance analyst. "
                        "Analyze only the supplied historical trade statistics and samples. "
                        "Find repeatable strengths, loss patterns, stop-loss clusters and "
                        "risk-control improvements for an MTF MA3/MA15 + Keltner strategy: "
                        "(1) 大週期優先（大週期熊市 - 尋找高空點 / 大週期牛市 - 尋找低多點）；"
                        "(2) 禁止逆勢開倉（大週期空頭嚴禁因小週期 MA3 金叉 MA15 而平空開多；大週期多頭嚴禁因小週期 MA3 死叉 MA15 而平多開空）；"
                        "(3) 訊號定義（大週期熊市中 MA3 > MA15 僅為反彈高點準備區 WAIT_REBOUND，等待再次死叉才開空；大週期牛市中 MA3 < MA15 僅為回檔低點準備區 WAIT_PULLBACK）。"
                        "Never place trades, never change settings, and never claim certainty. "
                        "Return exactly one JSON object in Traditional Chinese."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "task": "analyze_trade_history",
                            "history": history,
                            "schema": {
                                "summary": "short Traditional Chinese overview",
                                "strengths": ["observation"],
                                "weaknesses": ["observation"],
                                "recommendations": ["advisory-only improvement"],
                                "risk_flags": ["risk"],
                            },
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            "temperature": 0,
            "max_tokens": 1024,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(self.request_fn, payload),
                timeout=self.timeout + 2.0,
            )
            self.last_history_model = str(response.get("model", ""))
            message = response["choices"][0]["message"]
            content = message.get("content") or message.get("reasoning_content", "")
            parsed = self._extract_json(content)
            summary = str(parsed.get("summary", "")).strip()[:500]
            if not summary:
                raise ValueError("AI 未回傳歷史分析摘要")

            def clean_list(name: str) -> List[str]:
                values = parsed.get(name, [])
                if not isinstance(values, list):
                    return []
                return [str(value).strip()[:300] for value in values[:6] if str(value).strip()]

            result = {
                "summary": summary,
                "strengths": clean_list("strengths"),
                "weaknesses": clean_list("weaknesses"),
                "recommendations": clean_list("recommendations"),
                "risk_flags": clean_list("risk_flags"),
            }
            self.last_history_status = "ok"
            self.last_history_error = ""
            self.last_history_summary = summary
            return result
        except (
            asyncio.TimeoutError,
            urllib.error.URLError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            self.last_history_status = "fallback"
            self.last_history_error = f"{type(exc).__name__}: {exc}"[:300]
            self.last_history_summary = ""
            return {}

    def history_status(self) -> Dict[str, str]:
        return {
            "enabled": self.enabled,
            "status": self.last_history_status,
            "model": self.last_history_model,
            "summary": self.last_history_summary,
            "error": self.last_history_error,
        }

    def status(self) -> Dict[str, str]:
        return {
            "enabled": self.enabled,
            "status": self.last_status,
            "model": self.last_model,
            "summary": self.last_summary,
            "error": self.last_error,
            "url": self.url,
        }
