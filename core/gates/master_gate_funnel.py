"""
Master Gate Funnel & Holding Protection Module
極度嚴謹的自動化交易系統審查專家與程式架構模組
"""

import math
import logging
import time
from typing import Dict, Any, Optional, Tuple, NamedTuple

import pandas as pd

from core.config import (
    CONFIRM_CLOSE_BARS,
    MID_SLOPE_LOOKBACK,
    MIN_CHANNEL_WIDTH_PCT,
)

from core.services.entry_methods import MEME_SHORT_CONTINUATION_TRIGGERS
from core.services.candle_data import (
    CONSOLIDATION_MA_GAP_CHANNEL_FRACTION,
    closed_consolidation_evidence,
    closed_entry_candles,
)
from core.services.market_consolidation_filter import (
    check_entry_signal,
    evaluate_market_blacklist,
    is_market_in_consolidation,
)
from core.symbol_aliases import is_lobster_symbol, is_pepe_symbol
from core.gates.kc_room_policy import minimum_kc_half_channel_room_ratio

logger = logging.getLogger("MasterGateFunnel")

# Binance USDⓈ-M PRICE_FILTER tick sizes. A meme ATR of only a few ticks makes
# distance limits (MA15 bias, rail extension, exit buffers) trip on 2-3 ticks.
MEME_PRICE_TICK = {"龙虾/USDT": 0.00001, "CAP/USDT": 0.00001, "1000PEPE/USDT": 0.0000001}
MEME_DISTANCE_ATR_MIN_TICKS = 8
# Anti-chase limits (ATR multiples, symmetric LONG/SHORT), relaxed per Owner 2026-11-03.
MEME_MA15_EXTENSION_ATR = 1.0
MEME_BREAKOUT_MA15_EXTENSION_ATR = 1.0
MEME_BREAKOUT_OPEN_BEYOND_BAND_ATR = 0.25
PIVOT_KC_POS_LONG_MAX = 0.35
PIVOT_KC_POS_SHORT_MIN = 0.65
MEME_PIVOT_KC_POS_LONG_MAX = 0.75
MEME_PIVOT_KC_POS_SHORT_MIN = 0.25
PIVOT_MAX_ABSOLUTE_BIAS_ATR = 1.2

# Owner 2026-11-03: after a structure exit (KC flip / true pivot / 0.5 ATR AND-lock) the
# opposite side may open on the close bar and the next this-many 1m bars, symmetric.
REVERSE_WINDOW_BARS = 3
# Owner 2026-11-03: reverse only into a clear trend. KC middle moving < 0.05 ATR per bar is
# flat, and >= 2 MA5/MA15 crosses in the last 8 completed bars is chop; both block.
REVERSE_KC_FLAT_ATR = 0.05
REVERSE_CHOP_CROSSES = 2
REVERSE_TRIGGER = "TRIGGER_REVERSE_AFTER_STRUCTURE_EXIT"
MA_CROSS_SLOPE_TRIGGER = "TRIGGER_MA5_MA15_CROSS_WITH_TREND_SLOPE"
_STRUCTURE_EXITS: Dict[str, Tuple[str, float]] = {}


def _structure_reverse_reasons() -> frozenset:
    from core.gates.ultimate_short_exit_gatekeeper import (
        KC_FLIP_EXIT_REASONS,
        KC_MIDDLE_MA15_BREAK_REASONS,
        STRUCTURE_EXIT_REASONS,
        TRUE_OUTER_PIVOT_EXIT_REASONS,
    )
    from core.services.exits.strict_true_pivot import PROFIT_PIVOT_REASONS
    return frozenset(r.upper() for r in (
        *KC_FLIP_EXIT_REASONS.values(), *KC_MIDDLE_MA15_BREAK_REASONS.values(),
        *STRUCTURE_EXIT_REASONS.values(), *TRUE_OUTER_PIVOT_EXIT_REASONS.values(),
        *PROFIT_PIVOT_REASONS,
    ))


def _reverse_key(symbol) -> str:
    from core.symbol_aliases import to_canonical_display_symbol
    return to_canonical_display_symbol(symbol) or str(symbol)


def record_position_close(symbol, closed_side, reason, closed_at: Optional[float] = None) -> None:
    """Every successful close replaces the record; only structure exits open a reverse window."""
    try:
        key = _reverse_key(symbol)
        side = str(closed_side or "").upper()
        normalized_reason = str(reason or "").strip().upper()
        structure_reasons = _structure_reverse_reasons()
        is_structure_exit = any(
            normalized_reason == structure_reason
            or normalized_reason.endswith(f" {structure_reason}")
            for structure_reason in structure_reasons
        )
        if side in ("LONG", "SHORT") and is_structure_exit:
            _STRUCTURE_EXITS[key] = (side, float(closed_at if closed_at is not None else time.time()))
            logger.info("[REVERSE_WINDOW_OPEN] symbol=%s closed_side=%s reason=%s", key, side, reason)
        else:
            _STRUCTURE_EXITS.pop(key, None)
    except Exception as exc:  # recording must never break the close path
        logger.error("REVERSE_WINDOW_RECORD_FAILED symbol=%s error=%s", symbol, exc)


def reverse_window_side(symbol, now: Optional[float] = None) -> Optional[str]:
    record = _STRUCTURE_EXITS.get(_reverse_key(symbol))
    if not record:
        return None
    side, closed_at = record
    now = time.time() if now is None else now
    if not (closed_at <= now < math.floor(closed_at / 60) * 60 + (REVERSE_WINDOW_BARS + 1) * 60):
        return None
    return "LONG" if side == "SHORT" else "SHORT"


def meme_distance_atr(symbol, atr: float) -> float:
    """ATR used only for distance/bias limits; body triggers keep the raw ATR."""
    from core.symbol_aliases import is_meme_breakout_symbol, to_canonical_display_symbol
    if not is_meme_breakout_symbol(symbol):
        return atr
    tick = MEME_PRICE_TICK.get(to_canonical_display_symbol(symbol))
    if not tick or not math.isfinite(atr) or atr <= 0:
        return atr
    return max(atr, MEME_DISTANCE_ATR_MIN_TICKS * tick)


def pivot_kc_position_bounds(symbol) -> Tuple[float, float]:
    """Return the KC location bounds for confirmed pivot entries."""
    from core.symbol_aliases import is_meme_breakout_symbol
    if is_meme_breakout_symbol(symbol):
        return MEME_PIVOT_KC_POS_LONG_MAX, MEME_PIVOT_KC_POS_SHORT_MIN
    return PIVOT_KC_POS_LONG_MAX, PIVOT_KC_POS_SHORT_MIN


class MarketSnapshot(NamedTuple):
    symbol: str
    quote: float                # 最新報價
    open_price: float           # 當前 K 棒開盤價
    close_price: float          # 當前 K 棒最新收盤價/現價
    high_price: float           # 當前 K 棒最高價
    low_price: float            # 當前 K 棒最低價
    ma3_curr: float             # 當前 MA3
    ma3_prev: float             # 前一根 MA3
    ma5_curr: float             # 當前 MA5
    ma5_prev: float             # 前一根 MA5
    ma15_curr: float            # 當前 MA15
    ma15_prev: float            # 前一根 MA15
    kc_upper: float             # KC 上軌
    kc_middle: float            # KC 中軌
    kc_middle_prev: float       # 前一根 KC 中軌
    kc_lower: float             # KC 下軌
    atr: float                  # ATR 波動值
    macro_trend: str            # 大週期趨勢: "BULLISH", "BEARISH", "RANGE"
    ma_cross_count_8: int       # 近 8 根已收線 K 棒 MA5 與 MA15 交叉次數
    timeframe_ms: float = 60000.0
    is_closed: bool = True
    kc_width_max_20: float = 0.0  # 近 20 根已收線 KC 最大寬度；> 0 時改用相對收斂判定
    kc_middle_prev2: Optional[float] = None  # 前二根 KC 中軌（None = 非 frame 建立，不套用趨勢過濾）
    kc_middle_prev3: Optional[float] = None  # 前三根 KC 中軌
    adx: Optional[float] = None              # 最新已收線 ADX
    current_swing_low: Optional[float] = None   # 當前波段谷底低點 (Current_Swing_Low)
    prev_swing_low: Optional[float] = None      # 前一波段谷底低點 (Prev_Swing_Low)
    current_swing_high: Optional[float] = None  # 當前波段峰頂高點 (Current_Swing_High)
    prev_swing_high: Optional[float] = None     # 前一波段峰頂高點 (Prev_Swing_High)
    kc_width_prev: Optional[float] = None       # 前一根 KC 通道寬度 (KC_Width_prev)
    kc_width_ma5: Optional[float] = None        # 近 5 根 KC 通道平均寬度 (KC_Width_MA5)
    kc_lower_prev: Optional[float] = None       # 前一根 KC 下軌 (KC_Lower_prev)
    kc_upper_prev: Optional[float] = None       # 前一根 KC 上軌 (KC_Upper_prev)
    has_position: bool = False                  # 是否已有持倉 (防重複加碼/半山腰追高硬鎖)
    position_side: Optional[str] = None         # 當前持倉方向 ("LONG" / "SHORT")
    position_size: float = 0.0                  # 當前持倉數量 (position > 0 嚴禁二次開倉)
    ma_cross_count_10: Optional[int] = None
    ma_cross_age_long: Optional[int] = None
    ma_cross_age_short: Optional[int] = None
    ma_cross_count_12: Optional[int] = None
    consolidation_reason: Optional[str] = None
    consolidation_data_valid: Optional[bool] = None
    recent_kc_upper: Tuple[float, ...] = ()
    recent_kc_middle: Tuple[float, ...] = ()
    recent_kc_lower: Tuple[float, ...] = ()
    recent_closes: Tuple[float, ...] = ()
    recent_ma15: Tuple[float, ...] = ()
    channel_width_pct: Optional[float] = None
    current_swing_high: Optional[float] = None
    previous_swing_high: Optional[float] = None
    current_swing_low: Optional[float] = None
    previous_swing_low: Optional[float] = None


# Owner 2026-11-03: use the latest completed KC middle slope for entry direction.
MEME_TREND_KC_BARS = 1
MEME_MIN_KC_MIDDLE_SLOPE_ATR = 0.05
MEME_MIN_MA5_MIDDLE_DISTANCE_ATR = 0.10


def _slope_reaches_threshold(value: float, threshold: float) -> bool:
    return value >= threshold or math.isclose(value, threshold, rel_tol=1e-9, abs_tol=0)


def is_kc_middle_flat(current: float, previous: float, atr: float) -> bool:
    if not all(math.isfinite(value) for value in (current, previous, atr)) or atr <= 0:
        return False
    slope_floor = MEME_MIN_KC_MIDDLE_SLOPE_ATR * atr
    return not _slope_reaches_threshold(abs(current - previous), slope_floor)


# Owner 2026-11-03: MEME 1m KC widths are structurally < 1% of price, so the squeeze veto is
# relative: current width <= 25% of the widest of the last 20 closed bars (AGENTS.md rule).
MEME_SQUEEZE_RELATIVE_RATIO = 0.25
MEME_SQUEEZE_LOOKBACK = 20


class PositionSnapshot(NamedTuple):
    symbol: str
    side: str                   # "LONG" 或 "SHORT"
    entry_price: float          # 開倉成本價
    open_timestamp_ms: float    # 開倉時間戳 (毫秒)
    bars_held: int              # 已持倉 K 棒數
    peak_roe_pct: float         # 歷史最高 ROE 百分比 (如 15.0 代表 +15%)
    has_confirmed_pivot: bool   # 是否已收線確認三點真峰谷
    lowest_price_since_entry: float = 0.0   # 空單波段最低價
    highest_price_since_entry: float = 0.0  # 多單波段最高價
    estimated_net_pnl: Optional[float] = None


class GateDecision(NamedTuple):
    can_execute: bool
    action: str                 # "OPEN_LONG", "OPEN_SHORT", "HOLD", "CLOSE_POSITION"
    reason: str
    details: Dict[str, Any]


def market_snapshot_from_frame(frame, symbol, quote, macro_trend=None) -> MarketSnapshot:
    from core.services.exits.trend_lock import _closed_snapshot_fresh
    from core.services.data_pipeline import DataPipeline

    if not isinstance(frame, pd.DataFrame):
        raise ValueError("MEME_GATE_CLOSED_FRAME_REQUIRED")
    closed = closed_entry_candles(frame)
    if len(closed) < 10 or float(frame.attrs.get("timeframe_ms", 0)) != 60_000:
        raise ValueError("TEN_CLOSED_1M_BARS_REQUIRED")
    snapshot_ms = float(frame.attrs.get("snapshot_ms", 0))
    if not 0 <= time.time() * 1000 - snapshot_ms <= 180_000 or not _closed_snapshot_fresh(frame, closed):
        raise ValueError("MEME_GATE_STALE_SNAPSHOT")
    recent = closed.tail(8)
    keys = ("timestamp", "open", "high", "low", "close", "ma5", "ma15",
            "kc_upper", "kc_middle", "kc_lower", "atr")
    values = recent[list(keys)].astype(float)
    if any(not math.isfinite(v) or v <= 0 for v in values.to_numpy().flat):
        raise ValueError("MEME_GATE_INVALID_CLOSED_DATA")
    if any(not math.isclose(b - a, 60_000, abs_tol=1)
           for a, b in zip(values["timestamp"], values["timestamp"].iloc[1:])):
        raise ValueError("MEME_GATE_NONCONTIGUOUS_CANDLES")
    if any(row.high < max(row.open, row.close) or row.low > min(row.open, row.close)
           or not row.kc_lower < row.kc_middle < row.kc_upper for row in values.itertuples()):
        raise ValueError("MEME_GATE_INVALID_OHLC_OR_CHANNEL")
    spread = values["ma5"] - values["ma15"]
    signs = spread.map(lambda x: 1 if x > 0 else -1 if x < 0 else float("nan")).ffill()
    crosses = int((signs * signs.shift(1) < 0).sum())
    current, previous = closed.iloc[-1], closed.iloc[-2]
    widths = (closed["kc_upper"].astype(float) - closed["kc_lower"].astype(float)).tail(MEME_SQUEEZE_LOOKBACK)
    widths = widths[widths.map(lambda w: math.isfinite(w) and w > 0)]
    kc_width_max_20 = float(widths.max()) if len(widths) else 0.0
    macro_frame = frame.attrs.get("macro_frame")
    has_explicit_macro_frame = macro_frame is not None
    if macro_frame is None:
        macro_frame = closed
    calculated_snapshot = DataPipeline.calculate_snapshot(
        symbol, macro_frame, current_price=float(current["close"]),
    )
    calculated_macro = (
        str(calculated_snapshot.macro_trend).upper()
        if calculated_snapshot is not None
        else "NEUTRAL"
    )
    kc_mid_diff = float(current["kc_middle"]) - float(previous["kc_middle"])
    kc_slope_macro = "BULLISH" if kc_mid_diff > 0 else ("BEARISH" if kc_mid_diff < 0 else "NEUTRAL")
    explicit_attr_macro = str(frame.attrs.get("macro_trend") or "").upper()
    has_conflicting_slope_col = False
    if "macro_kc_middle_slope" in frame.columns:
        try:
            col_slope = float(frame["macro_kc_middle_slope"].iloc[-1])
            if (col_slope > 0 and kc_mid_diff < 0) or (col_slope < 0 and kc_mid_diff > 0):
                has_conflicting_slope_col = True
        except Exception:
            pass
    if (
        not has_explicit_macro_frame
        and not has_conflicting_slope_col
        and kc_slope_macro in ("BULLISH", "BEARISH")
        and calculated_macro != kc_slope_macro
        and (not explicit_attr_macro or explicit_attr_macro == kc_slope_macro)
    ):
        calculated_macro = kc_slope_macro
    macro = str(macro_trend or explicit_attr_macro or calculated_macro).upper()
    # Neither an upstream label nor a local override may hide contrary macro evidence.
    if calculated_macro in ("BULLISH", "BEARISH") and macro != calculated_macro:
        if macro in ("BULLISH", "BEARISH"):
            raise ValueError("MEME_GATE_MACRO_EVIDENCE_CONFLICT")
        macro = calculated_macro
    from core.services.candle_data import closed_ma_cross_count
    cross_count_10 = closed_ma_cross_count(frame, 10)
    if cross_count_10 is None:
        raise ValueError("MEME_GATE_INVALID_MA_CROSS_HISTORY")
    consolidation = closed_consolidation_evidence(frame, 12)
    if consolidation is None:
        raise ValueError("MEME_GATE_INVALID_CONSOLIDATION_HISTORY")
    cross_ages = {"LONG": None, "SHORT": None}
    spreads = (
        closed.tail(10)["ma5"].astype(float)
        - closed.tail(10)["ma15"].astype(float)
    ).to_numpy()
    for index in range(1, len(spreads)):
        if spreads[index - 1] <= 0 < spreads[index]:
            cross_ages["LONG"] = len(spreads) - 1 - index
        elif spreads[index - 1] >= 0 > spreads[index]:
            cross_ages["SHORT"] = len(spreads) - 1 - index
    structure_lookback = max(MID_SLOPE_LOOKBACK, CONFIRM_CLOSE_BARS) + 2
    structure_rows = closed.tail(structure_lookback)
    swing_lookback = max(2, MID_SLOPE_LOOKBACK)
    previous_swing_rows = closed.iloc[-2 * swing_lookback:-swing_lookback]
    current_swing_rows = closed.iloc[-swing_lookback:]
    return MarketSnapshot(
        symbol=symbol, quote=float(quote), open_price=float(current["open"]),
        close_price=float(current["close"]), high_price=float(current["high"]),
        low_price=float(current["low"]),
        ma3_curr=float(current["ma3"]) if "ma3" in current.index else float(current["ma5"]),
        ma3_prev=float(previous["ma3"]) if "ma3" in previous.index else float(previous["ma5"]),
        ma5_curr=float(current["ma5"]), ma5_prev=float(previous["ma5"]),
        ma15_curr=float(current["ma15"]), ma15_prev=float(previous["ma15"]),
        kc_upper=float(current["kc_upper"]), kc_middle=float(current["kc_middle"]),
        kc_middle_prev=float(previous["kc_middle"]), kc_lower=float(current["kc_lower"]),
        atr=float(previous["atr"]), macro_trend=macro, ma_cross_count_8=crosses,
        is_closed=True, kc_width_max_20=kc_width_max_20,
        kc_middle_prev2=float(values["kc_middle"].iloc[-3]),
        kc_middle_prev3=float(values["kc_middle"].iloc[-4]),
        adx=float(current["adx"]) if "adx" in current.index else None,
        ma_cross_count_10=cross_count_10,
        ma_cross_count_12=consolidation["cross_count_12"],
        consolidation_reason=consolidation["reason"],
        consolidation_data_valid=True,
        ma_cross_age_long=cross_ages["LONG"],
        ma_cross_age_short=cross_ages["SHORT"],
        kc_lower_prev=float(previous["kc_lower"]),
        kc_upper_prev=float(previous["kc_upper"]),
        recent_kc_upper=tuple(structure_rows["kc_upper"].astype(float)),
        recent_kc_middle=tuple(structure_rows["kc_middle"].astype(float)),
        recent_kc_lower=tuple(structure_rows["kc_lower"].astype(float)),
        recent_closes=tuple(structure_rows["close"].astype(float)),
        recent_ma15=tuple(structure_rows["ma15"].astype(float)),
        channel_width_pct=(
            float(current["kc_upper"] - current["kc_lower"])
            / float(current["kc_middle"])
            if float(current["kc_middle"]) > 0 else None
        ),
        current_swing_high=(
            float(current_swing_rows["high"].max())
            if len(current_swing_rows) >= swing_lookback else None
        ),
        previous_swing_high=(
            float(previous_swing_rows["high"].max())
            if len(previous_swing_rows) >= swing_lookback else None
        ),
        current_swing_low=(
            float(current_swing_rows["low"].min())
            if len(current_swing_rows) >= swing_lookback else None
        ),
        previous_swing_low=(
            float(previous_swing_rows["low"].min())
            if len(previous_swing_rows) >= swing_lookback else None
        ),
    )


def evaluate_meme_entry_frame(
    frame,
    symbol,
    side,
    quote,
    *,
    last_closed_at=None,
    macro_trend=None,
    allow_kc_location_override=False,
    allow_bearish_pullback_override=False,
    allow_confirmed_breakout_override=False,
    allow_confirmed_pivot_override=False,
    allow_early_base_breakout=False,
):
    """Common qualification only; independent entry/order authority is still required."""
    from core.symbol_aliases import is_meme_breakout_symbol
    if not is_meme_breakout_symbol(symbol):
        return GateDecision(True, "FILTER_PASS", "MEME_GATE_NOT_APPLICABLE", {})
    try:
        snapshot = market_snapshot_from_frame(frame, symbol, quote, macro_trend)
        if allow_kc_location_override:
            expected_macro = "BULLISH" if side == "LONG" else "BEARISH"
            slope = snapshot.kc_middle - snapshot.kc_middle_prev
            sign = 1 if side == "LONG" else -1
            if (
                side not in ("LONG", "SHORT")
                or str(snapshot.macro_trend).upper() != expected_macro
                or sign * slope <= 0
                or sign * (snapshot.quote - snapshot.kc_middle) <= 0
            ):
                return GateDecision(
                    False,
                    "HOLD",
                    "BLOCKED_TREND_LOCATION_AUTHORITY_INVALID",
                    {},
                )
        if allow_bearish_pullback_override:
            width = snapshot.kc_upper - snapshot.kc_lower
            location = (
                (snapshot.close_price - snapshot.kc_lower) / width
                if width > 0 else math.nan
            )
            quote_location = (
                (snapshot.quote - snapshot.kc_lower) / width
                if width > 0 else math.nan
            )
            if (
                side != "SHORT"
                or str(snapshot.macro_trend).upper() != "BEARISH"
                or snapshot.kc_middle >= snapshot.kc_middle_prev
                or snapshot.close_price >= snapshot.open_price
                or snapshot.ma5_curr >= snapshot.ma5_prev
                or snapshot.ma5_curr >= snapshot.ma15_curr
                or not 0.65 <= location <= 1.0
                or not 0.65 <= quote_location <= 1.0
            ):
                return GateDecision(
                    False,
                    "HOLD",
                    "BLOCKED_BEARISH_PULLBACK_OVERRIDE_INVALID",
                    {},
                )
        cooldown = False
        if last_closed_at is not None:
            closed_at = float(last_closed_at)
            if closed_at >= 1e11:
                closed_at /= 1000
            if not math.isfinite(closed_at) or closed_at <= 0 or closed_at > time.time():
                raise ValueError("MEME_GATE_INVALID_CLOSE_IDENTITY")
            # Post-exit cooldown: 2 complete 1m bars; priority channels are exempt in the filters.
            ready_at = math.ceil(closed_at / 60) * 60 + 120
            cooldown = time.time() < ready_at
        return MasterGateFunnel.evaluate_entry_filters(
            snapshot,
            side,
            cooldown,
            allow_kc_location_override=allow_kc_location_override,
            allow_bearish_pullback_override=allow_bearish_pullback_override,
            allow_confirmed_breakout_override=allow_confirmed_breakout_override,
            allow_confirmed_pivot_override=allow_confirmed_pivot_override,
            allow_early_base_breakout=allow_early_base_breakout,
        )
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError) as exc:
        logger.error("MEME_GATE_DATA_BLOCK symbol=%s error=%s", symbol, exc)
        return GateDecision(False, "HOLD", "MEME_GATE_DATA_BLOCK", {"error": str(exc)})


class MasterGateFunnel:
    """交易系統開平倉審查與防誤觸總閘門"""

    # ─────────────────────────────────────────────────────────────
    # 🧭 Layer A: 市場狀態與震盪過濾引擎 (Market Regime Engine)
    # ─────────────────────────────────────────────────────────────
    @classmethod
    def evaluate_market_regime(cls, m: MarketSnapshot) -> Tuple[str, Dict[str, Any]]:
        """
        四維度獨立市場狀態分類引擎（Phase S1 架構核心）：
        結合 KC 通道寬度與變化率、KC 中軌斜率、MA5/MA15 糾纏度 (ma_cross_count_8)、ADX 與波段高低點結構 (HL/LH)：
        1. "CHOP_CONSOLIDATION"（真正無方向死水震盪）：禁止新開倉
        2. "SQUEEZE_PREPARATION"（窄幅壓縮蓄勢待發）：等待有效突破進場
        3. "REVERSAL_ZONE"（極值反轉區）：允許 Mode A 谷底/峰頂極值反轉進場
        4. "TREND_BULLISH" / "TREND_BEARISH"（明確多頭/空頭趨勢或回踩）：允許 Mode B 順勢延續進場
        """
        kc_width = m.kc_upper - m.kc_lower
        atr = m.atr if (math.isfinite(m.atr) and m.atr > 0) else 0.0
        kc_slope = m.kc_middle - m.kc_middle_prev
        ma15_slope = m.ma15_curr - m.ma15_prev
        slope_floor = MEME_MIN_KC_MIDDLE_SLOPE_ATR * atr if atr > 0 else 0.0
        kc_position = (m.close_price - m.kc_lower) / kc_width if kc_width > 0 else 0.5

        if math.isfinite(m.kc_width_max_20) and m.kc_width_max_20 > 0:
            limit = MEME_SQUEEZE_RELATIVE_RATIO * m.kc_width_max_20
            squeezed = kc_width < limit or math.isclose(kc_width, limit, rel_tol=1e-9)
        else:
            squeezed = (kc_width / m.quote < 0.010) if m.quote > 0 else False

        cross_count = (
            m.ma_cross_count_12
            if m.ma_cross_count_12 is not None
            else m.ma_cross_count_10
            if m.ma_cross_count_10 is not None
            else m.ma_cross_count_8
        )
        ma_gap_ratio = abs(m.ma5_curr - m.ma15_curr) / m.ma15_curr if m.ma15_curr > 0 else 0.0
        # 即時開口解鎖（優先權高於歷史交叉計數）：
        # 只要 ma_spread_pct >= 0.0005 (0.05% 以上)，或 收盤價已突破 KC_mid 且 MA5 剛完成金叉／死叉，立即強制解除「盤整中」鎖定
        just_golden_crossed = (m.ma5_prev <= m.ma15_prev and m.ma5_curr > m.ma15_curr)
        just_death_crossed = (m.ma5_prev >= m.ma15_prev and m.ma5_curr < m.ma15_curr)
        mid_breakout = (
            (just_golden_crossed and m.close_price > m.kc_middle) or
            (just_death_crossed and m.close_price < m.kc_middle)
        )
        ma_spread_unlocked = (ma_gap_ratio >= 0.0005) or mid_breakout

        # 盤整鎖定條件：僅當 ma_spread_pct < 0.0005 (兩線高度粘合) 且最近 12 根 1m K 線內交叉次數 >= 3 次
        is_chop_consolidation = (
            not ma_spread_unlocked
            and ma_gap_ratio < 0.0005
            and cross_count is not None
            and cross_count >= 3
        )

        meta = {
            "kc_width": kc_width,
            "kc_slope": kc_slope,
            "ma15_slope": ma15_slope,
            "ma_cross_count_12": cross_count,
            "ma_gap_ratio": ma_gap_ratio,
            "ma_spread_unlocked": ma_spread_unlocked,
            "consolidation_reason": m.consolidation_reason,
            "squeezed": False,
            "kc_position": kc_position,
            "adx": m.adx,
        }

        if is_chop_consolidation:
            return "CHOP_CONSOLIDATION", meta
        if m.close_price >= m.kc_middle or m.ma5_curr >= m.ma15_curr:
            return "TREND_BULLISH", meta
        return "TREND_BEARISH", meta

    # ─────────────────────────────────────────────────────────────
    # 🎯 Layer B: 雙模態進場引擎 (Mode A 極值反轉 vs Mode B 趨勢延續)
    # ─────────────────────────────────────────────────────────────
    @classmethod
    def evaluate_mode_a_reversal_entry(cls, m: MarketSnapshot, side: str) -> Tuple[bool, Optional[str]]:
        """
        Mode A（極值反轉進場 — Exhaustion & Pivot Reversal Entry）：
        在真正谷底附近提早做多、真正峰頂附近提早做空，不必等待滯後 EMA40/EMA60 交叉，
        但必須同時具備：極值區位置 + 動能衰竭反轉 K 棒 + 收盤越過 MA5 且 MA5 拐頭 + 結構保護。
        """
        if not m.is_closed or not math.isfinite(m.atr) or m.atr <= 0:
            return False, None
        kc_width = m.kc_upper - m.kc_lower
        if kc_width <= 0:
            return False, None
        kc_pos = (m.close_price - m.kc_lower) / kc_width
        open_pos = (m.open_price - m.kc_lower) / kc_width
        low_pos = (m.low_price - m.kc_lower) / kc_width
        high_pos = (m.high_price - m.kc_lower) / kc_width

        if side == "LONG":
            if m.close_price <= m.open_price or m.quote <= m.open_price:
                return False, None
            # Mode A 谷底反轉：收盤價站上 MA5 且 MA5 拐頭向上（提早反轉，不強制等待 MA5 > MA15 交叉）
            if m.close_price <= m.ma5_curr or m.ma5_curr <= m.ma5_prev:
                return False, None
            if m.current_swing_low is not None and m.prev_swing_low is not None and m.current_swing_low <= m.prev_swing_low:
                return False, None
            if cls.is_bottom_pivot_long(m):
                return True, "TRIGGER_BOTTOM_PIVOT_CROSS"
            in_valley_zone = (low_pos <= 0.35 or open_pos <= 0.50) and kc_pos <= 0.85
            body = m.close_price - m.open_price
            if in_valley_zone and body >= 0.35 * m.atr:
                return True, "TRIGGER_MODE_A_VALLEY_REVERSAL_LONG"

        elif side == "SHORT":
            if m.close_price >= m.open_price or m.quote >= m.open_price:
                return False, None
            # Mode A 峰頂反轉：收盤價跌破 MA5 且 MA5 拐頭向下（提早反轉，不強制等待 MA5 < MA15 交叉）
            if m.close_price >= m.ma5_curr or m.ma5_curr >= m.ma5_prev:
                return False, None
            if m.current_swing_high is not None and m.prev_swing_high is not None and m.current_swing_high >= m.prev_swing_high:
                return False, None
            if cls.is_top_pivot_short(m):
                return True, "TRIGGER_TOP_PIVOT_CROSS"
            in_peak_zone = (high_pos >= 0.65 or open_pos >= 0.50) and kc_pos >= 0.15
            body = m.open_price - m.close_price
            if in_peak_zone and body >= 0.35 * m.atr:
                return True, "TRIGGER_MODE_A_PEAK_REVERSAL_SHORT"

        return False, None

    @classmethod
    def evaluate_mode_b_continuation_entry(cls, m: MarketSnapshot, side: str) -> Tuple[bool, Optional[str]]:
        """
        Mode B（趨勢延續與有效突破進場 — Trend Continuation Entry）：
        僅在趨勢方向明確（KC 中軌與均線同向排列）且有有效突破或回踩中軌轉強時進場，
        嚴格執行防追高追低（Anti-Chase）限制。
        """
        if not m.is_closed or not math.isfinite(m.atr) or m.atr <= 0:
            return False, None
        if side == "LONG":
            if m.close_price <= m.open_price or m.ma5_curr <= m.ma15_curr or m.ma5_curr <= m.ma5_prev:
                return False, None
            if m.kc_middle <= m.kc_middle_prev:
                return False, None
            if cls.is_early_breakout_long(m):
                return True, "TRIGGER_1145_EARLY_BREAKOUT"
            if cls.is_squeeze_breakout_long(m):
                return True, "TRIGGER_1148_SQUEEZE_BREAKOUT"
            if cls.is_expansion(m, "LONG"):
                return True, "TRIGGER_A_SQUEEZE_EXPANSION"
            if cls.is_early_long(m):
                return True, "TRIGGER_EARLY_0748_BREAKOUT"
            if cls.is_outer_rail_continuation(m, "LONG"):
                return True, "TRIGGER_OUTER_RAIL_CONTINUATION_LONG"
            if (
                m.kc_middle <= m.low_price <= m.kc_middle + 0.35 * m.atr
                and m.ma5_prev > m.ma15_prev and m.ma5_curr > m.ma15_curr
            ):
                return True, "TRIGGER_B_PULLBACK_KC_MIDDLE_BOUNCE"
            if cls.is_slope_aligned_trend_entry(m, "LONG"):
                return True, "TRIGGER_ALIGNED_TREND_SLOPES"

        elif side == "SHORT":
            if m.close_price >= m.open_price or m.ma5_curr >= m.ma15_curr or m.ma5_curr >= m.ma5_prev:
                return False, None
            if m.kc_middle >= m.kc_middle_prev:
                return False, None
            if cls.is_big_body_breakout(m, "SHORT"):
                return True, "TRIGGER_EARLY_BREAKDOWN_CHANNEL"
            if cls.is_expansion(m, "SHORT"):
                return True, "TRIGGER_A_EARLY_BODY_BREAKDOWN"
            if (
                m.close_price < m.kc_lower
                and m.quote < m.kc_lower
                and m.close_price < m.open_price
                and (m.kc_middle - m.kc_middle_prev) < 0
                and m.ma15_curr < m.ma15_prev
                and m.ma5_curr < m.ma5_prev
            ):
                return True, "TRIGGER_B_BREAKDOWN_LOWER_RAIL"
            if cls.is_slope_aligned_trend_entry(m, "SHORT"):
                return True, "TRIGGER_ALIGNED_TREND_SLOPES"
            if cls.is_outer_rail_continuation(m, "SHORT"):
                return True, "TRIGGER_OUTER_RAIL_CONTINUATION_SHORT"

        return False, None

    # ─────────────────────────────────────────────────────────────
    # 🚫 黑名單與無效訊號過濾 (符合任一即強制 HOLD)
    # ─────────────────────────────────────────────────────────────
    @classmethod
    def evaluate_market_blacklist(cls, m: MarketSnapshot) -> Tuple[bool, str]:
        values = (m.quote, m.open_price, m.close_price, m.high_price, m.low_price,
                  m.ma5_curr, m.ma5_prev, m.ma15_curr, m.ma15_prev,
                  m.kc_upper, m.kc_middle, m.kc_middle_prev, m.kc_lower, m.atr)
        if (any(not math.isfinite(v) or v <= 0 for v in values)
                or not m.kc_lower < m.kc_middle < m.kc_upper
                or m.high_price < max(m.open_price, m.close_price)
                or m.low_price > min(m.open_price, m.close_price)
                or m.timeframe_ms != 60_000 or not m.is_closed):
            return True, "VETO_INVALID_MARKET_DATA"
        if m.consolidation_data_valid is False:
            return True, "VETO_INVALID_CONSOLIDATION_HISTORY"
        ma_gap_ratio = abs(m.ma5_curr - m.ma15_curr) / m.ma15_curr if m.ma15_curr > 0 else 0.0
        just_golden_crossed = (m.ma5_prev <= m.ma15_prev and m.ma5_curr > m.ma15_curr)
        just_death_crossed = (m.ma5_prev >= m.ma15_prev and m.ma5_curr < m.ma15_curr)
        mid_breakout = (
            (just_golden_crossed and m.close_price > m.kc_middle) or
            (just_death_crossed and m.close_price < m.kc_middle)
        )
        ma_spread_unlocked = (ma_gap_ratio >= 0.0005) or mid_breakout
        stale_ma_chop_reason = m.consolidation_reason in {
            "VETO_MA5_MA15_CHOP", "VETO_MA5_MA15_TIGHT_GAP",
            "VETO_MA5_MA15_TIGHT_BOND",
        }
        if m.consolidation_reason and not (ma_spread_unlocked and stale_ma_chop_reason):
            return True, m.consolidation_reason
        cross_count = m.ma_cross_count_12 if m.ma_cross_count_12 is not None else (m.ma_cross_count_10 if m.ma_cross_count_10 is not None else m.ma_cross_count_8)
        if not ma_spread_unlocked and cross_count is not None and cross_count >= 3 and ma_gap_ratio < 0.0005:
            return True, "VETO_MA5_MA15_CHOP"
        expansion = (
            cls.is_expansion(m, "LONG") or cls.is_expansion(m, "SHORT")
            or cls.is_early_long(m) or cls.is_top_pivot_short(m)
            or cls.is_squeeze_breakout_long(m) or cls.is_bottom_pivot_long(m)
            or cls.is_big_body_breakout(m, "LONG") or cls.is_big_body_breakout(m, "SHORT")
            or cls.is_outer_rail_continuation(m, "LONG") or cls.is_outer_rail_continuation(m, "SHORT")
            or cls.is_continuation_entry(m, "LONG") or cls.is_continuation_entry(m, "SHORT")
            or cls.is_express_trend_entry(m, "LONG") or cls.is_express_trend_entry(m, "SHORT")
        )
        return False, "PASS_MARKET_HEALTHY"

    @staticmethod
    def is_expansion(m: MarketSnapshot, side: str) -> bool:
        sign = 1 if side == "LONG" else -1
        body = sign * (m.close_price - m.open_price)
        threshold = (0.8 if side == "LONG" else 0.7) * m.atr
        return (
            (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and sign * (m.close_price - m.kc_middle) > 0
            and sign * (m.close_price - m.ma15_curr) > 0
        )

    @staticmethod
    def is_early_long(m: MarketSnapshot) -> bool:
        from core.symbol_aliases import is_meme_breakout_symbol
        body = m.close_price - m.open_price
        threshold = (0.18 if is_meme_breakout_symbol(m.symbol) else 0.40) * m.atr
        return (
            m.is_closed
            and body > 0
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and m.close_price > m.kc_middle
            and m.close_price > m.ma15_curr
            and m.ma5_curr > m.ma5_prev
            and m.ma5_curr >= m.ma15_curr
        )

    @staticmethod
    def is_bottom_v_long(m: MarketSnapshot) -> bool:
        from core.symbol_aliases import is_meme_breakout_symbol
        body = m.close_price - m.open_price
        threshold = (0.22 if is_meme_breakout_symbol(m.symbol) else 0.50) * m.atr
        return (
            MasterGateFunnel.is_early_long(m)
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and m.ma5_prev > m.ma15_prev
            and m.ma5_curr > m.ma15_curr
        )

    @staticmethod
    def is_early_breakout_long(m: MarketSnapshot) -> bool:
        body = m.close_price - m.open_price
        threshold = 0.50 * m.atr
        return (
            MasterGateFunnel.is_early_long(m)
            and m.ma5_curr > m.ma15_curr
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and (m.open_price <= m.kc_middle or m.open_price <= m.ma15_curr)
        )

    @classmethod
    def is_squeeze_breakout(cls, m: MarketSnapshot, side: str) -> bool:
        """判定是否為收口擠壓後的強勢實體突破 (多空對稱)。"""
        if not m.is_closed or not math.isfinite(m.atr) or m.atr <= 0:
            return False
        kc_width = m.kc_upper - m.kc_lower
        if not (math.isfinite(kc_width) and kc_width > 0):
            return False
        # 擠壓狀態使用既有專案定義 (相對收斂或絕對收斂 < 1.5% 通道帶寬)
        kc_width_ratio = (kc_width / m.quote) if (m.quote and m.quote > 0) else 1.0
        is_abs_squeezed = kc_width_ratio < 0.015
        if math.isfinite(m.kc_width_max_20) and m.kc_width_max_20 > 0:
            limit = MEME_SQUEEZE_RELATIVE_RATIO * m.kc_width_max_20
            is_squeezed = (
                kc_width < limit
                or math.isclose(kc_width, limit, rel_tol=1e-9)
                or (m.kc_width_prev is not None and m.kc_width_prev <= limit)
                or is_abs_squeezed
            )
        else:
            is_squeezed = is_abs_squeezed
        if not is_squeezed:
            return False

        sign = 1 if side == "LONG" else -1
        body = sign * (m.close_price - m.open_price)
        body_req = 0.35 * m.atr
        # 實體符合強勢突破標準
        if not (body >= body_req or math.isclose(body, body_req, rel_tol=1e-9)):
            return False
        # 突破方向與 MA5/MA15 一致
        if sign * (m.ma5_curr - m.ma15_curr) <= 0:
            return False
        # MA5 斜率方向一致
        if sign * (m.ma5_curr - m.ma5_prev) <= 0:
            return False
        # MA5 與 MA15 距離正在擴大
        spread_curr = sign * (m.ma5_curr - m.ma15_curr)
        spread_prev = sign * (m.ma5_prev - m.ma15_prev)
        if spread_curr < spread_prev:
            return False
        # 價格有實際突破行為 (突破外軌或有效突破中軌)
        if side == "LONG":
            valid_break = (
                m.close_price > m.kc_upper
                or (m.open_price <= m.kc_middle and m.close_price > m.kc_middle + 0.15 * m.atr)
            )
        else:
            valid_break = (
                m.close_price < m.kc_lower
                or (m.open_price >= m.kc_middle and m.close_price < m.kc_middle - 0.15 * m.atr)
            )
        return bool(valid_break)

    @classmethod
    def is_squeeze_breakout_short(cls, m: MarketSnapshot) -> bool:
        """空單收口擠壓突破。"""
        return cls.is_squeeze_breakout(m, "SHORT")

    @classmethod
    def is_squeeze_breakout_long(cls, m: MarketSnapshot) -> bool:
        if cls.is_squeeze_breakout(m, "LONG"):
            return True
        body = m.close_price - m.open_price
        threshold = 0.70 * m.atr
        return (
            m.is_closed and body > 0
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and m.close_price > m.kc_upper
            and m.ma5_curr > m.ma15_curr
        )

    @staticmethod
    def _turned_down(values: Tuple[float, ...]) -> bool:
        lookback = max(2, MID_SLOPE_LOOKBACK)
        if len(values) < lookback + 2 or not all(math.isfinite(v) for v in values):
            return False
        prior_slope = values[-lookback - 1] - values[-lookback - 2]
        recent_slopes = [b - a for a, b in zip(values[-lookback - 1:-1], values[-lookback:])]
        return prior_slope > 0 and len(recent_slopes) == lookback and all(slope < 0 for slope in recent_slopes)

    @staticmethod
    def _turned_up(values: Tuple[float, ...]) -> bool:
        lookback = max(2, MID_SLOPE_LOOKBACK)
        if len(values) < lookback + 2 or not all(math.isfinite(v) for v in values):
            return False
        prior_slope = values[-lookback - 1] - values[-lookback - 2]
        recent_slopes = [b - a for a, b in zip(values[-lookback - 1:-1], values[-lookback:])]
        return prior_slope < 0 and len(recent_slopes) == lookback and all(slope > 0 for slope in recent_slopes)

    @classmethod
    def is_confirmed_reversal(cls, m: MarketSnapshot, side: str) -> bool:
        """Closed-bar, two-sided conservative KC/MA/structure reversal confirmation."""
        side = str(side or "").upper()
        if (
            side not in ("LONG", "SHORT")
            or not m.is_closed
            or m.timeframe_ms != 60_000.0
            or not math.isfinite(m.atr)
            or m.atr <= 0
            or m.channel_width_pct is None
            or not math.isfinite(m.channel_width_pct)
            or m.channel_width_pct < MIN_CHANNEL_WIDTH_PCT
        ):
            return False

        count = max(2, CONFIRM_CLOSE_BARS)
        closes = m.recent_closes[-count:]
        middles = m.recent_kc_middle[-count:]
        ma15 = m.recent_ma15[-count:]
        if not (len(closes) == len(middles) == len(ma15) == count):
            return False
        if not all(math.isfinite(v) for v in (*closes, *middles, *ma15)):
            return False

        if side == "SHORT":
            confirmed_below_mid = all(close < middle for close, middle in zip(closes, middles))
            ma15_down = len(ma15) >= 2 and all(b < a for a, b in zip(ma15, ma15[1:]))
            return bool(
                cls._turned_down(m.recent_kc_upper)
                and cls._turned_down(m.recent_kc_middle)
                and confirmed_below_mid
                and ma15_down
                and m.ma15_curr < m.kc_middle
                and m.close_price < m.open_price
                and m.current_swing_high is not None
                and m.previous_swing_high is not None
                and m.current_swing_high < m.previous_swing_high
            )

        confirmed_above_mid = all(close > middle for close, middle in zip(closes, middles))
        ma15_up = len(ma15) >= 2 and all(b > a for a, b in zip(ma15, ma15[1:]))
        return bool(
            cls._turned_up(m.recent_kc_lower)
            and cls._turned_up(m.recent_kc_middle)
            and confirmed_above_mid
            and ma15_up
            and m.ma15_curr > m.kc_middle
            and m.close_price > m.open_price
            and m.current_swing_low is not None
            and m.previous_swing_low is not None
            and m.current_swing_low > m.previous_swing_low
        )

    @classmethod
    def is_top_pivot_short(cls, m: MarketSnapshot) -> bool:
        body = m.open_price - m.close_price
        kc_width = m.kc_upper - m.kc_lower
        kc_position = (
            (m.close_price - m.kc_lower) / kc_width if kc_width > 0 else math.nan
        )
        _, short_min = pivot_kc_position_bounds(m.symbol)
        flat_macro_aligned = (
            is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            and str(m.macro_trend).upper() == "BEARISH"
        )
        return bool(
            body > 0 and math.isfinite(kc_position) and kc_position >= short_min
            and cls.is_confirmed_reversal(m, "SHORT")
        )

    @classmethod
    def is_bottom_pivot_long(cls, m: MarketSnapshot) -> bool:
        """LONG mirror of the top-pivot death-cross channel."""
        body = m.close_price - m.open_price
        kc_width = m.kc_upper - m.kc_lower
        kc_position = (
            (m.close_price - m.kc_lower) / kc_width if kc_width > 0 else math.nan
        )
        long_max, _ = pivot_kc_position_bounds(m.symbol)
        flat_macro_aligned = (
            is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            and str(m.macro_trend).upper() == "BULLISH"
        )
        in_bottom_zone = (
            math.isfinite(kc_position)
            and (
                kc_position <= long_max
                or (
                    m.open_price <= m.kc_middle
                    and m.close_price < m.kc_upper
                    and (m.kc_middle > m.kc_middle_prev or flat_macro_aligned)
                    and m.ma15_curr > m.ma15_prev
                    and body >= 0.80 * m.atr
                )
            )
        )
        return bool(
            body > 0 and in_bottom_zone
            and cls.is_confirmed_reversal(m, "LONG")
        )

    @classmethod
    def evaluate_position_flip(
        cls, m: MarketSnapshot, position_side: str,
    ) -> Optional[Tuple[str, str]]:
        """Return the opposite side only for a closed, confirmed top/bottom reversal."""
        return cls.evaluate_top_bottom_flip(m, position_side)

    @classmethod
    def evaluate_top_bottom_flip(
        cls, m: MarketSnapshot, position_side: Optional[str] = None,
    ) -> Optional[Tuple[str, str]]:
        """Return a reversal only after both rails, midline, closes and structure confirm."""
        if not m.is_closed or m.timeframe_ms != 60_000.0:
            return None
        side = str(position_side or "").upper() if position_side else None
        if cls.is_confirmed_reversal(m, "SHORT") and (side is None or side in ("LONG", "FLAT", "")):
            return "SHORT", "TRIGGER_TOP_PIVOT_CROSS"
        if cls.is_confirmed_reversal(m, "LONG") and (side is None or side in ("SHORT", "FLAT", "")):
            return "LONG", "TRIGGER_BOTTOM_PIVOT_CROSS"
        return None

    @classmethod
    def pivot_kc_location_veto(cls, m: MarketSnapshot, side: str) -> Optional[str]:
        """Retain the location veto except for a confirmed Meme reversal pivot."""
        width = m.kc_upper - m.kc_lower
        if (
            not math.isfinite(width) or width <= 0
            or side not in ("LONG", "SHORT")
            or not math.isfinite(m.close_price)
        ):
            return "VETO_PIVOT_KC_LOCATION_DATA"
        from core.symbol_aliases import is_meme_breakout_symbol

        confirmed_pivot = (
            is_meme_breakout_symbol(m.symbol)
            and (
                side == "SHORT" and (cls.is_top_pivot_short(m) or cls.evaluate_position_flip(m, "LONG") == ("SHORT", "TRIGGER_TOP_PIVOT_CROSS"))
                or side == "LONG" and (cls.is_bottom_pivot_long(m) or cls.evaluate_position_flip(m, "SHORT") == ("LONG", "TRIGGER_BOTTOM_PIVOT_CROSS"))
            )
        )
        if confirmed_pivot:
            return None
        kc_position = (m.close_price - m.kc_lower) / width
        if not math.isfinite(kc_position):
            return "VETO_PIVOT_KC_LOCATION_DATA"
        long_max, short_min = PIVOT_KC_POS_LONG_MAX, PIVOT_KC_POS_SHORT_MIN
        if side == "LONG" and kc_position > long_max and not math.isclose(
            kc_position, long_max, rel_tol=1e-12, abs_tol=0,
        ):
            return "VETO_LONG_PIVOT_KC_POSITION"
        if side == "SHORT" and kc_position < short_min and not math.isclose(
            kc_position, short_min, rel_tol=1e-12, abs_tol=0,
        ):
            return "VETO_SHORT_PIVOT_KC_POSITION"
        return None

    @staticmethod
    def is_big_body_breakout(m: MarketSnapshot, side: str) -> bool:
        """Closed body >= 0.6 ATR that breaks out of the band from inside it on this bar."""
        sign = 1 if side == "LONG" else -1
        body = sign * (m.close_price - m.open_price)
        threshold = 0.60 * m.atr
        band = m.kc_upper if side == "LONG" else m.kc_lower
        open_tolerance = MEME_BREAKOUT_OPEN_BEYOND_BAND_ATR * m.atr
        return (
            m.is_closed
            and body > 0
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and sign * (m.close_price - band) > 0
            and sign * (m.open_price - band) <= open_tolerance
        )

    @staticmethod
    def is_outer_rail_continuation(m: MarketSnapshot, side: str) -> bool:
        """Closed directional continuation bar outside the KC outer rail with aligned MA5/KC slopes."""
        if side not in ("LONG", "SHORT") or not math.isfinite(m.atr) or m.atr <= 0:
            return False
        sign = 1 if side == "LONG" else -1
        body = sign * (m.close_price - m.open_price)
        threshold = 0.25 * m.atr
        band = m.kc_upper if side == "LONG" else m.kc_lower
        open_tolerance = MEME_BREAKOUT_OPEN_BEYOND_BAND_ATR * m.atr
        return (
            m.is_closed
            and body > 0
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and sign * (m.close_price - band) > 0
            and sign * (m.open_price - band) <= open_tolerance
            and sign * (m.ma5_curr - m.ma5_prev) > 0
            and sign * (m.kc_middle - m.kc_middle_prev) > 0
        )

    @staticmethod
    def is_continuation_entry(m: MarketSnapshot, side: str) -> bool:
        """Continuation entry when price remains on the trend side of KC middle/outer rail with body >= 0.30 ATR."""
        if side not in ("LONG", "SHORT") or not math.isfinite(m.atr) or m.atr <= 0:
            return False
        from core.symbol_aliases import is_meme_breakout_symbol
        sign = 1 if side == "LONG" else -1
        body = sign * (m.close_price - m.open_price)
        threshold = (0.15 if is_meme_breakout_symbol(m.symbol) else 0.30) * m.atr
        return (
            m.is_closed
            and body > 0
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and sign * (m.close_price - m.kc_middle) > 0
            and sign * (m.ma5_curr - m.ma15_curr) > 0
            and sign * (m.ma5_curr - m.ma5_prev) > 0
            and sign * (m.kc_middle - m.kc_middle_prev) > 0
        )

    @staticmethod
    def is_express_trend_entry(m: MarketSnapshot, side: str) -> bool:
        """Express Trend Channel: trend-aligned breakout/continuation with body >= 0.35 ATR,
        MA5 > MA15 (or < for short) diverging in direction, and close beyond KC middle/MA15 or outer rail."""
        if side not in ("LONG", "SHORT") or not math.isfinite(m.atr) or m.atr <= 0:
            return False
        from core.symbol_aliases import is_meme_breakout_symbol
        sign = 1 if side == "LONG" else -1
        body = sign * (m.close_price - m.open_price)
        threshold = (0.18 if is_meme_breakout_symbol(m.symbol) else 0.35) * m.atr
        band = m.kc_upper if side == "LONG" else m.kc_lower
        beyond_mid_or_rail = (
            (sign * (m.close_price - m.kc_middle) > 0 and sign * (m.close_price - m.ma15_curr) > 0)
            or sign * (m.close_price - band) > 0
        )
        return (
            m.is_closed
            and body > 0
            and (body >= threshold or math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0))
            and beyond_mid_or_rail
            and sign * (m.ma5_curr - m.ma15_curr) > 0
            and sign * (m.ma5_curr - m.ma5_prev) > 0
            and sign * (m.kc_middle - m.kc_middle_prev) > 0
        )

    @staticmethod
    def is_ma_cross_slope_entry(m: MarketSnapshot, side: str) -> bool:
        """A recent MA5/MA15 cross aligns with a directional closed KC midline and candle."""
        if side not in ("LONG", "SHORT") or not m.is_closed:
            return False
        age = m.ma_cross_age_long if side == "LONG" else m.ma_cross_age_short
        sign = 1 if side == "LONG" else -1
        return (
            age is not None and 0 <= age <= 3
            and sign * (m.kc_middle - m.kc_middle_prev) > 0
            and sign * (m.close_price - m.open_price) > 0
            and sign * (m.ma5_curr - m.ma15_curr) > 0
        )

    @staticmethod
    def is_slope_aligned_trend_entry(m: MarketSnapshot, side: str) -> bool:
        """Allow a post-cross entry once direction and all three slopes are established."""
        if side not in ("LONG", "SHORT") or not math.isfinite(m.atr) or m.atr <= 0:
            return False
        sign = 1 if side == "LONG" else -1
        slope_floor = MEME_MIN_KC_MIDDLE_SLOPE_ATR * m.atr
        return (
            sign * (m.ma5_curr - m.ma15_curr) > 0
            and _slope_reaches_threshold(sign * (m.kc_middle - m.kc_middle_prev), slope_floor)
            and _slope_reaches_threshold(sign * (m.ma5_curr - m.ma5_prev), slope_floor)
            and _slope_reaches_threshold(sign * (m.ma15_curr - m.ma15_prev), slope_floor)
        )

    @staticmethod
    def is_reverse_after_structure_exit(m: MarketSnapshot, side: str) -> bool:
        """Opposite-side entry right after a structure exit, only into a clear trend: KC middle
        moving that way by >= 0.05 ATR, no MA5/MA15 chop, MA5 beyond MA15 and turning the same
        way, directional candle, close and quote beyond KC middle and MA15 (anti-chase in filters)."""
        if side not in ("LONG", "SHORT") or reverse_window_side(m.symbol) != side:
            return False
        sign = 1 if side == "LONG" else -1
        atr = meme_distance_atr(m.symbol, m.atr)
        if not (math.isfinite(atr) and atr > 0):
            return False
        kc_move, flat_limit = sign * (m.kc_middle - m.kc_middle_prev), REVERSE_KC_FLAT_ATR * atr
        return (
            (kc_move >= flat_limit or math.isclose(kc_move, flat_limit, rel_tol=1e-9, abs_tol=0))
            and m.ma_cross_count_8 < REVERSE_CHOP_CROSSES
            and sign * (m.ma5_curr - m.ma15_curr) > 0
            and sign * (m.close_price - m.open_price) > 0
            and sign * (m.ma5_curr - m.ma5_prev) > 0
            and all(sign * (price - level) > 0
                    for price in (m.quote, m.close_price) for level in (m.kc_middle, m.ma15_curr))
        )

    @classmethod
    def is_profit_lock_reentry(cls, m: MarketSnapshot, side: str) -> bool:
        """Authorize same-trend re-entry only after a closed-bar MA5 retest/reclaim."""
        if side not in ("LONG", "SHORT"):
            return False
        sign = 1.0 if side == "LONG" else -1.0
        # A continuation candle alone is not a pullback re-entry. Require the
        # completed candle to test MA5 and then close back on the trend side;
        # this prevents the priority channel from acting as an unconditional
        # cooldown bypass during uninterrupted or stretched moves.
        ma5_retest_reclaimed = (
            m.low_price <= m.ma5_curr
            and m.close_price > m.ma5_curr
            if side == "LONG"
            else m.high_price >= m.ma5_curr
            and m.close_price < m.ma5_curr
        )
        return (
            m.is_closed
            and math.isfinite(m.atr) and m.atr > 0
            and sign * (m.ma5_curr - m.ma15_curr) > 0
            and sign * (m.ma5_curr - m.ma5_prev) > 0
            and sign * (m.ma15_curr - m.ma15_prev) >= 0
            and sign * (m.kc_middle - m.kc_middle_prev) > 0
            and sign * (m.close_price - m.open_price) > 0
            and sign * (m.close_price - m.ma5_curr) > 0
            and sign * (m.quote - m.ma5_curr) >= 0
            and ma5_retest_reclaimed
        )

    @classmethod
    def priority_channel(cls, m: MarketSnapshot, side: str) -> Optional[str]:
        """Priority triggers that may bypass the post-exit cooldown."""
        if cls.is_ma_cross_slope_entry(m, side):
            return "TRIGGER_B_MA_CROSS"
        if cls.is_reverse_after_structure_exit(m, side):
            return REVERSE_TRIGGER
        if side == "SHORT":
            if cls.is_profit_lock_reentry(m, "SHORT"):
                return "TRIGGER_PROFIT_LOCK_REENTRY_SHORT"
            if cls.is_top_pivot_short(m):
                return "TRIGGER_TOP_PIVOT_CROSS"
            if cls.is_squeeze_breakout_short(m):
                return "TRIGGER_1148_SQUEEZE_BREAKOUT"
            if cls.is_big_body_breakout(m, "SHORT"):
                return "TRIGGER_EARLY_BREAKDOWN_CHANNEL"
            if cls.is_outer_rail_continuation(m, "SHORT"):
                return "TRIGGER_OUTER_RAIL_CONTINUATION_SHORT"
            if cls.is_slope_aligned_trend_entry(m, "SHORT"):
                return "TRIGGER_ALIGNED_TREND_SLOPES"
        elif side == "LONG":
            if cls.is_profit_lock_reentry(m, "LONG"):
                return "TRIGGER_PROFIT_LOCK_REENTRY_LONG"
            if cls.is_bottom_pivot_long(m):
                return "TRIGGER_BOTTOM_PIVOT_CROSS"
            if cls.is_squeeze_breakout_long(m):
                return "TRIGGER_1148_SQUEEZE_BREAKOUT"
            if cls.is_big_body_breakout(m, "LONG"):
                return "TRIGGER_EARLY_BREAKOUT_CHANNEL"
            if cls.is_outer_rail_continuation(m, "LONG"):
                return "TRIGGER_OUTER_RAIL_CONTINUATION_LONG"
            if cls.is_slope_aligned_trend_entry(m, "LONG"):
                return "TRIGGER_ALIGNED_TREND_SLOPES"
        return None

    @staticmethod
    def swing_trend_block(
        m: MarketSnapshot,
        side: str,
        priority: Optional[str] = None,
        *,
        allow_confirmed_breakout_override: bool = False,
        allow_confirmed_pivot_override: bool = False,
        allow_confirmed_early_base_override: bool = False,
    ) -> Optional[str]:
        """Require directional KC movement without treating a small slope as consolidation."""
        sign = 1 if side == "LONG" else -1
        if not math.isfinite(m.atr) or m.atr <= 0:
            return "VETO_INVALID_MARKET_DATA"
        breakout_priority = priority in {
            "TRIGGER_PROFIT_LOCK_REENTRY_LONG",
            "TRIGGER_PROFIT_LOCK_REENTRY_SHORT",
            "TRIGGER_EARLY_BREAKOUT_CHANNEL",
            "TRIGGER_EARLY_BREAKDOWN_CHANNEL",
            "TRIGGER_1145_EARLY_BREAKOUT",
            "TRIGGER_1148_SQUEEZE_BREAKOUT",
            "TRIGGER_A_EARLY_BODY_BREAKDOWN",
            "TRIGGER_A_SQUEEZE_EXPANSION",
            "TRIGGER_EXPRESS_TREND_LONG",
            "TRIGGER_EXPRESS_TREND_SHORT",
            "TRIGGER_OUTER_RAIL_CONTINUATION_LONG",
            "TRIGGER_OUTER_RAIL_CONTINUATION_SHORT",
            "TRIGGER_CONTINUATION_ENTRY_LONG",
            "TRIGGER_CONTINUATION_ENTRY_SHORT",
            "TRIGGER_EXPRESS_TREND_ENTRY_LONG",
            "TRIGGER_EXPRESS_TREND_ENTRY_SHORT",
        }
        pivot_turn = priority in {
            "TRIGGER_TOP_PIVOT_CROSS", "TRIGGER_BOTTOM_PIVOT_CROSS",
            "SWING_PIVOT_SHORT", "SWING_PIVOT_LONG", "TRIGGER_MODE_A_VALLEY_REVERSAL_LONG",
            "TRIGGER_MODE_A_PEAK_REVERSAL_SHORT",
            "TRIGGER_MA3_KC_RAIL_TURN_LONG", "TRIGGER_MA3_KC_RAIL_TURN_SHORT",
        }
        kc_flat = is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
        macro_direction = str(m.macro_trend).upper()
        priority_flat_pivot_authorized = (
            pivot_turn
            and kc_flat
            and macro_direction == ("BULLISH" if side == "LONG" else "BEARISH")
        )
        flat_breakout_authorized = (
            allow_confirmed_breakout_override
            and kc_flat
            and macro_direction == ("BULLISH" if side == "LONG" else "BEARISH")
        )
        flat_pivot_authorized = (
            allow_confirmed_pivot_override
            and kc_flat
            and macro_direction == ("BULLISH" if side == "LONG" else "BEARISH")
        )
        flat_early_base_authorized = (
            allow_confirmed_early_base_override
            and kc_flat
            and macro_direction != ("BEARISH" if side == "LONG" else "BULLISH")
        )
        flat_structure_authorized = (
            priority_flat_pivot_authorized
            or flat_breakout_authorized
            or flat_pivot_authorized
            or flat_early_base_authorized
        )
        if (
            sign * (m.kc_middle - m.kc_middle_prev) <= 0
            and not pivot_turn
            and not flat_pivot_authorized
            and not flat_breakout_authorized
            and not flat_early_base_authorized
        ):
            return f"BLOCKED_{side}_KC_DIRECTION"
        return None

    @classmethod
    def has_valid_priority_entry(cls, m: MarketSnapshot, side: str) -> bool:
        decision = (
            cls.evaluate_open_long(m) if side == "LONG"
            else cls.evaluate_open_short(m)
        )
        return bool(decision.can_execute and decision.details.get("priority_channel"))

    @classmethod
    def evaluate_entry_filters(
        cls,
        m: MarketSnapshot,
        side: str,
        is_in_cooldown: bool = False,
        *,
        allow_kc_location_override: bool = False,
        allow_bearish_pullback_override: bool = False,
        allow_confirmed_breakout_override: bool = False,
        allow_confirmed_pivot_override: bool = False,
        allow_early_base_breakout: bool = False,
    ) -> GateDecision:
        details = {"symbol": m.symbol, "quote": m.quote, "macro": m.macro_trend}
        def block(reason):
            logger.info("[%s] symbol=%s side=%s", reason, m.symbol, side)
            if side == "SHORT":
                logger.info("[VETO_SHORT] symbol=%s reason=%s", m.symbol, reason)
            return GateDecision(False, "HOLD", reason, details)
        if side not in ("LONG", "SHORT"):
            return block("VETO_INVALID_ENTRY_SIDE")
        # Owner 2026-11-22: unconditional anti-chase entry contract. Keep this
        # ahead of every pivot, breakout, meme, and MA-cross override so all
        # callers (including re-entry and direct funnel evaluation) agree.
        try:
            close_price = float(m.close_price)
            open_price = float(m.open_price)
            kc_middle = float(m.kc_middle)
            kc_upper = float(m.kc_upper)
            kc_lower = float(m.kc_lower)
            if not all(math.isfinite(v) for v in (
                close_price, open_price, kc_middle, kc_upper, kc_lower
            )):
                return block("VETO_ENTRY_KC_SPACE_DATA_INVALID")
            if side == "LONG" and close_price <= open_price:
                return block("BLOCKED_LONG_DIRECTIONAL_CANDLE")
            if side == "SHORT" and close_price >= open_price:
                return block("BLOCKED_SHORT_DIRECTIONAL_CANDLE")
            if side == "LONG":
                half_channel = kc_upper - kc_middle
                if half_channel <= 0:
                    return block("VETO_ENTRY_KC_SPACE_DATA_INVALID")
                remaining_room = (kc_upper - close_price) / half_channel
                min_room = minimum_kc_half_channel_room_ratio(m.symbol)
                if remaining_room < min_room:
                    return block(f"BLOCKED_LONG_KC_{int(min_room * 100)}PCT_ROOM_ANTI_CHASE")
            else:
                half_channel = kc_middle - kc_lower
                if half_channel <= 0:
                    return block("VETO_ENTRY_KC_SPACE_DATA_INVALID")
                remaining_room = (close_price - kc_lower) / half_channel
                min_room = minimum_kc_half_channel_room_ratio(m.symbol)
                if remaining_room < min_room:
                    return block(f"BLOCKED_SHORT_KC_{int(min_room * 100)}PCT_ROOM_ANTI_CHASE")
        except (TypeError, ValueError, OverflowError):
            return block("VETO_ENTRY_KC_SPACE_DATA_INVALID")
        macro_direction = str(m.macro_trend).upper()
        flat_breakout_authorized = (
            allow_confirmed_breakout_override
            and is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            and macro_direction == ("BULLISH" if side == "LONG" else "BEARISH")
        )
        confirmed_pivot_authorized = (
            allow_confirmed_pivot_override
            and macro_direction == ("BULLISH" if side == "LONG" else "BEARISH")
        )
        flat_pivot_authorized = (
            confirmed_pivot_authorized
            and is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
        )
        flat_early_base_authorized = (
            allow_early_base_breakout
            and is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            and macro_direction != ("BEARISH" if side == "LONG" else "BULLISH")
        )
        flat_structure_authorized = (
            flat_breakout_authorized
            or flat_pivot_authorized
            or flat_early_base_authorized
        )
        try:
            priority = cls.priority_channel(m, side)
        except (TypeError, ValueError):
            priority = None
        if priority:
            details["priority_channel"] = priority
        terminal_pivot = priority in {
            "TRIGGER_TOP_PIVOT_CROSS", "TRIGGER_BOTTOM_PIVOT_CROSS",
            "TRIGGER_MA3_KC_RAIL_TURN_LONG", "TRIGGER_MA3_KC_RAIL_TURN_SHORT",
            "TRIGGER_MA3_KC_RAIL_TURN", "TRIGGER_VALLEY_REVERSAL_FLIP",
            "TRIGGER_PEAK_REVERSAL_FLIP", "TRIGGER_MODE_A_VALLEY_REVERSAL_LONG",
            "TRIGGER_MODE_A_PEAK_REVERSAL_SHORT",
        }
        if m.consolidation_data_valid is False:
            return block("VETO_INVALID_CONSOLIDATION_HISTORY")
        ma_gap_ratio = abs(m.ma5_curr - m.ma15_curr) / m.ma15_curr
        ma_spread_unlocked = ma_gap_ratio >= 0.0015
        stale_ma_chop_reason = m.consolidation_reason in {
            "VETO_MA5_MA15_CHOP", "VETO_MA5_MA15_TIGHT_GAP",
            "VETO_MA5_MA15_TIGHT_BOND",
        }
        if (m.consolidation_reason and not terminal_pivot
                and not (ma_spread_unlocked and stale_ma_chop_reason)):
            return block(m.consolidation_reason)
        confirmed_short_continuation = (
            side == "SHORT"
            and (is_lobster_symbol(m.symbol) or is_pepe_symbol(m.symbol))
            and m.is_closed
            and priority in MEME_SHORT_CONTINUATION_TRIGGERS
        )
        CONTINUATION_PRIORITY_TRIGGERS = {
            REVERSE_TRIGGER,
            "TRIGGER_PROFIT_LOCK_REENTRY_LONG",
            "TRIGGER_PROFIT_LOCK_REENTRY_SHORT",
            "TRIGGER_OUTER_RAIL_CONTINUATION_LONG",
            "TRIGGER_OUTER_RAIL_CONTINUATION_SHORT",
            "TRIGGER_CONTINUATION_ENTRY_LONG",
            "TRIGGER_CONTINUATION_ENTRY_SHORT",
            "TRIGGER_EXPRESS_TREND_ENTRY_LONG",
            "TRIGGER_EXPRESS_TREND_ENTRY_SHORT",
            "TRIGGER_EARLY_BREAKDOWN_CHANNEL",
            "TRIGGER_EARLY_BREAKOUT_CHANNEL",
            "TRIGGER_ALIGNED_TREND_SLOPES",
            "TRIGGER_A_EARLY_BODY_BREAKDOWN",
            "TRIGGER_1145_EARLY_BREAKOUT",
            "TRIGGER_1148_SQUEEZE_BREAKOUT",
        }
        if is_in_cooldown:
            # 冷卻期日誌：明確顯示剩餘 K 棒數（STATE_COOLDOWN_ACTIVE 格式符合 AGENTS.md 規格）
            cooldown_remaining = getattr(m, "_cooldown_remaining_bars", "?")
            logger.info(
                "[STATE_COOLDOWN_ACTIVE (Remaining: %s K-lines)] symbol=%s side=%s — 平倉後強制冷卻中，禁止開倉",
                cooldown_remaining, m.symbol, side,
            )
            # 結束了後面有走勢要延續開倉（強制上車）：
            # 若為反轉觸發或滿足強勢外軌延續開倉（AGENTS.md 模組二：實體運行在 KC 外軌強勢區）/ 大實體破軌，豁免平倉冷卻期，立即授權上車！
            is_continuation_pass = (
                priority in CONTINUATION_PRIORITY_TRIGGERS
                or cls.is_reverse_after_structure_exit(m, side)
                or (
                    side == "SHORT"
                    and (
                        cls.is_outer_rail_continuation(m, "SHORT")
                        or cls.is_big_body_breakout(m, "SHORT")
                    )
                )
                or (
                    side == "LONG"
                    and (
                        cls.is_outer_rail_continuation(m, "LONG")
                        or cls.is_big_body_breakout(m, "LONG")
                    )
                )
            )
            if not is_continuation_pass:
                return block("BLOCKED_BY_POST_EXIT_COOLDOWN")
        blocked, reason = cls.evaluate_market_blacklist(m)
        if blocked and not (terminal_pivot and reason == "VETO_FLAT_KC_MIDLINE_CHOP"):
            return block(reason)
        sign = 1 if side == "LONG" else -1
        pivot_reversal = priority in {
            "TRIGGER_TOP_PIVOT_CROSS", "TRIGGER_BOTTOM_PIVOT_CROSS",
            "SWING_PIVOT_SHORT", "SWING_PIVOT_LONG", "TRIGGER_MODE_A_VALLEY_REVERSAL_LONG",
            "TRIGGER_MODE_A_PEAK_REVERSAL_SHORT",
            "TRIGGER_MA3_KC_RAIL_TURN_LONG", "TRIGGER_MA3_KC_RAIL_TURN_SHORT",
            "TRIGGER_MA3_KC_RAIL_TURN", "TRIGGER_VALLEY_REVERSAL_FLIP", "TRIGGER_PEAK_REVERSAL_FLIP",
        }
        ma_cross_entry = priority == "TRIGGER_B_MA_CROSS"
        if ma_cross_entry:
            cross_age = m.ma_cross_age_long if side == "LONG" else m.ma_cross_age_short
            try:
                cross_age = int(cross_age)
            except (TypeError, ValueError, OverflowError):
                cross_age = None
            # Age is zero-based: 0 means the latest candle, so ages 0..2
            # correspond to the most recent one through three candles.
            if cross_age is None or not 0 <= cross_age <= 2:
                return block(f"BLOCKED_{side}_MA_CROSS_STALE_OVER_3_BARS")
        from core.symbol_aliases import is_meme_breakout_symbol
        big_body_breakout = cls.is_big_body_breakout(m, side)
        slope_floor = MEME_MIN_KC_MIDDLE_SLOPE_ATR * m.atr
        slope_aligned_breakout = (
            _slope_reaches_threshold(sign * (m.ma15_curr - m.ma15_prev), slope_floor)
            and _slope_reaches_threshold(sign * (m.kc_middle - m.kc_middle_prev), slope_floor)
            and _slope_reaches_threshold(sign * (m.ma5_curr - m.ma5_prev), slope_floor)
            and (
                big_body_breakout
                or (
                    sign * (m.close_price - m.open_price) >= 0.30 * m.atr
                    and sign * (m.close_price - (m.kc_upper if side == "LONG" else m.kc_lower)) <= 0
                )
            )
        )
        valid_outer_breakout = (
            big_body_breakout
            or cls.is_outer_rail_continuation(m, side)
            or flat_breakout_authorized
        )
        # 通道獲利空間足夠（Room Ready，拒絕貼軌內側追單，如 09:13 龍蝦買在 kc_upper 下方僅剩 5.7% 空間）：
        # 做多：若未突破 KC 上軌 (close <= kc_upper) 且非從中軌以下起漲之底部反轉/穿中軌 (open > kc_middle)，
        #       價格到 KC 上軌剩餘空間必須至少 20% 通道寬度 (kc_position <= 0.80)，貼著上軌內側無利可圖嚴禁追多！
        # 做空：若未跌破 KC 下軌 (close >= kc_lower) 且非從中軌以上起跌之頂部反轉/穿中軌 (open < kc_middle)，
        #       價格到 KC 下軌剩餘空間必須至少 20% 通道寬度 (kc_position >= 0.20)，貼著下軌內側無利可圖嚴禁追空！
        kc_width = m.kc_upper - m.kc_lower
        if (
            math.isfinite(kc_width) and kc_width > 0 and not pivot_reversal
            and not ma_cross_entry
            and not allow_kc_location_override
        ):
            kc_pos = (m.close_price - m.kc_lower) / kc_width
            from core.symbol_aliases import is_meme_breakout_symbol as _is_meme_gate_sym
            _is_meme = _is_meme_gate_sym(m.symbol)
            upper_room_limit = 0.92 if _is_meme else 0.80
            lower_room_limit = 0.08 if _is_meme else 0.20
            if (
                side == "LONG"
                and m.close_price <= m.kc_upper
                and m.open_price > m.kc_middle
                and kc_pos > upper_room_limit
                and not math.isclose(kc_pos, upper_room_limit, rel_tol=1e-9, abs_tol=0)
            ):
                return block("BLOCKED_LONG_INSUFFICIENT_KC_ROOM_ANTI_CHASE")
            if (
                side == "SHORT"
                and m.close_price >= m.kc_lower
                and m.open_price < m.kc_middle
                and kc_pos < lower_room_limit
                and not math.isclose(kc_pos, lower_room_limit, rel_tol=1e-9, abs_tol=0)
            ):
                return block("BLOCKED_SHORT_INSUFFICIENT_KC_ROOM_ANTI_CHASE")

        if is_meme_breakout_symbol(m.symbol):
            distance_atr = meme_distance_atr(m.symbol, m.atr)
            directional_and_aligned = (
                sign * (m.close_price - m.open_price) > 0
                and sign * (m.ma5_curr - m.ma5_prev) > 0
                and sign * (m.ma5_curr - m.ma15_curr) > 0
            )
            if directional_and_aligned:
                if side == "SHORT" and m.close_price - m.kc_lower < 0 and not valid_outer_breakout:
                    return block("VETO_SHORT_BELOW_KC_LOWER_ANTI_CHASE")
                if side == "LONG" and m.close_price - m.kc_upper > 0 and not valid_outer_breakout:
                    return block("VETO_LONG_ABOVE_KC_UPPER_ANTI_CHASE")
            if not confirmed_short_continuation:
                max_ext_mult = 1.8 if is_meme_breakout_symbol(m.symbol) else 1.0
                effective_distance_atr = max_ext_mult * distance_atr
                if slope_aligned_breakout and abs(m.quote - m.close_price) <= 0.25 * distance_atr:
                    if (
                        abs(m.open_price - m.ma15_curr) > effective_distance_atr
                        and not math.isclose(
                            abs(m.open_price - m.ma15_curr), effective_distance_atr,
                            rel_tol=1e-12, abs_tol=0,
                        )
                    ):
                        return block(f"BLOCKED_{side}_MA15_EXTENSION_1_ATR")
                elif any(
                    abs(price - m.ma15_curr) > effective_distance_atr
                    and not math.isclose(
                        abs(price - m.ma15_curr), effective_distance_atr,
                        rel_tol=1e-12, abs_tol=0,
                    )
                    for price in (m.quote, m.close_price)
                ):
                    return block(f"BLOCKED_{side}_MA15_EXTENSION_1_ATR")
        reverse_entry = priority == REVERSE_TRIGGER
        macro = str(m.macro_trend).upper()
        if macro not in ("BULLISH", "BEARISH", "RANGE", "NEUTRAL"):
            return block("VETO_MACRO_TREND_UNKNOWN")
        bearish_pullback_override = False
        if allow_bearish_pullback_override:
            width = m.kc_upper - m.kc_lower
            close_location = (
                (m.close_price - m.kc_lower) / width
                if math.isfinite(width) and width > 0 else math.nan
            )
            quote_location = (
                (m.quote - m.kc_lower) / width
                if math.isfinite(width) and width > 0 else math.nan
            )
            bearish_pullback_override = (
                side == "SHORT"
                and macro == "BEARISH"
                and m.kc_middle < m.kc_middle_prev
                and m.close_price < m.open_price
                and m.ma5_curr < m.ma5_prev
                and m.ma5_curr < m.ma15_curr
                and 0.65 <= close_location <= 1.0
                and 0.65 <= quote_location <= 1.0
            )
            if not bearish_pullback_override:
                return block("BLOCKED_BEARISH_PULLBACK_OVERRIDE_INVALID")
        if pivot_reversal:
            location_veto = (
                None
                if allow_kc_location_override
                else cls.pivot_kc_location_veto(m, side)
            )
            if location_veto:
                return block(location_veto)
            details["macro_kc_position_policy"] = "CONFIRMED_PIVOT_EXCEPTION"
            bias_limit = PIVOT_MAX_ABSOLUTE_BIAS_ATR * m.atr
            if any(
                abs(price - m.ma15_curr) > bias_limit
                and not math.isclose(
                    abs(price - m.ma15_curr), bias_limit, rel_tol=1e-12, abs_tol=0,
                )
                for price in (m.close_price, m.quote)
            ):
                return block(f"VETO_{side}_PIVOT_MA15_ABSOLUTE_BIAS")
            body = abs(m.close_price - m.open_price)
            upper_wick = m.high_price - max(m.open_price, m.close_price)
            lower_wick = min(m.open_price, m.close_price) - m.low_price
            if (
                side == "LONG" and upper_wick > body
                or side == "SHORT" and lower_wick > body
            ):
                return block(f"VETO_{side}_PIVOT_EXHAUSTION_WICK")
        if ma_cross_entry:
            rail_distance = 0.15 * m.atr
            if (
                side == "LONG"
                and max(m.quote, m.close_price) >= m.kc_upper - rail_distance
            ):
                return block("BLOCKED_LONG_KC_UPPER_ANTI_CHASE_015_ATR")
            if (
                side == "SHORT"
                and min(m.quote, m.close_price) <= m.kc_lower + rail_distance
            ):
                return block("BLOCKED_SHORT_KC_LOWER_ANTI_CHASE_015_ATR")
        if macro == ("BEARISH" if side == "LONG" else "BULLISH"):
            return block(f"BLOCKED_{side}_MACRO_TREND_CONFLICT")
        squeeze_breakout_long = side == "LONG" and cls.is_squeeze_breakout_long(m)
        # A fresh top/bottom turn bypasses only the lagging KC slope filter.
        trend_block = cls.swing_trend_block(
            m,
            side,
            priority,
            allow_confirmed_breakout_override=flat_breakout_authorized,
            allow_confirmed_pivot_override=flat_pivot_authorized,
            allow_confirmed_early_base_override=flat_early_base_authorized,
        )
        if trend_block:
            return block(trend_block)
        required_levels = (
            ()
            if bearish_pullback_override or confirmed_pivot_authorized or ma_cross_entry
            else (m.kc_middle, m.ma15_curr)
        )
        if any(sign * (price - level) <= 0
               for price in (m.quote, m.close_price) for level in required_levels):
            return block(f"BLOCKED_{side}_PRICE_MIDDLE_MA15")
        # Owner 2026-11-03: every channel needs MA5 already beyond MA15 on both bars, sloping
        # with the side; the fresh-cross bar never opens unless it is a valid priority cross.
        touch_breakout_cross = (
            math.isclose(m.ma5_curr, m.ma15_curr, rel_tol=1e-9, abs_tol=1e-12)
            and sign * (m.ma5_prev - m.ma15_prev) < 0
            and big_body_breakout
            and sign * (m.open_price - m.ma15_curr) < 0
            and cls.is_ma_cross_slope_entry(m, side)
        )
        if ma_cross_entry:
            if sign * (m.ma5_curr - m.ma15_curr) <= 0:
                return block(f"BLOCKED_{side}_MA5_MA15_CROSS_NOT_ACTIVE")
        elif sign * (m.ma5_curr - m.ma5_prev) <= 0 or (
            sign * (m.ma5_curr - m.ma15_curr) <= 0 and not touch_breakout_cross
        ):
            return block(f"BLOCKED_{side}_MA5_DIRECTION_OR_ALIGNMENT")
        fresh_cross = sign * (m.ma5_prev - m.ma15_prev) <= 0 or touch_breakout_cross
        fresh_cross_priority = (
            priority in {
                "TRIGGER_TOP_PIVOT_CROSS", "TRIGGER_BOTTOM_PIVOT_CROSS",
                MA_CROSS_SLOPE_TRIGGER,
            }
            or cls.is_ma_cross_slope_entry(m, side)
        )
        if fresh_cross and not fresh_cross_priority:
            return block(f"BLOCKED_{side}_MA5_MA15_FRESH_CROSS")
        if sign * (m.close_price - m.open_price) <= 0:
            return block(f"BLOCKED_{side}_DIRECTIONAL_CANDLE")
        if is_meme_breakout_symbol(m.symbol):
            if (
                side == "SHORT" and m.close_price - m.kc_lower < 0
                and not valid_outer_breakout and not allow_kc_location_override
            ):
                return block("VETO_SHORT_BELOW_KC_LOWER_ANTI_CHASE")
            if (
                side == "LONG" and m.close_price - m.kc_upper > 0
                and not valid_outer_breakout and not allow_kc_location_override
            ):
                return block("VETO_LONG_ABOVE_KC_UPPER_ANTI_CHASE")
        extreme = max(m.quote, m.close_price) if sign == 1 else min(m.quote, m.close_price)
        # Anti-bottom/top chase: a fresh band break is measured from where the bar started.
        distance_atr = meme_distance_atr(m.symbol, m.atr)
        if not is_meme_breakout_symbol(m.symbol):
            chase_extension = (
                m.kc_lower - extreme if side == "SHORT" else extreme - m.kc_upper
            )
            if chase_extension > 0.5 * m.atr and not cls.is_big_body_breakout(m, side):
                reason = (
                    "BLOCKED_SHORT_CHASE_KC_LOWER_EXTENSION"
                    if side == "SHORT" else "BLOCKED_LONG_CHASE_KC_UPPER_EXTENSION"
                )
                return block(reason)

        def over_limit(value, multiple):
            cap = multiple * distance_atr
            return value > cap and not math.isclose(value, cap, rel_tol=1e-12, abs_tol=0)

        is_meme = is_meme_breakout_symbol(m.symbol)
        open_bias_breakout = slope_aligned_breakout and abs(m.quote - m.close_price) <= 0.25 * distance_atr
        ma15_base_limit = 1.5 if is_meme else MEME_MA15_EXTENSION_ATR
        ma15_limit = (
            3.5 if open_bias_breakout or confirmed_short_continuation
            else MEME_BREAKOUT_MA15_EXTENSION_ATR if big_body_breakout
            else ma15_base_limit
        )
        extreme_over = over_limit(sign * (extreme - m.ma15_curr), ma15_base_limit)
        if over_limit(sign * (extreme - m.ma15_curr), ma15_limit):
            return block(f"BLOCKED_{side}_MA15_EXTENSION_1_ATR")
        bias_price = m.open_price if (big_body_breakout or open_bias_breakout) else extreme
        bias_limit = (
            3.5 if confirmed_short_continuation
            else MEME_BREAKOUT_MA15_EXTENSION_ATR
            if big_body_breakout or open_bias_breakout
            else ma15_base_limit
        )
        if over_limit(sign * (bias_price - m.ma15_curr), bias_limit):
            return block(f"BLOCKED_{side}_MA15_EXTENSION_1_ATR")
        # When the bias-from-open exemption was actually needed, cap the rail extension tightly.
        breakout_priority = priority in {
            "TRIGGER_PROFIT_LOCK_REENTRY_LONG",
            "TRIGGER_PROFIT_LOCK_REENTRY_SHORT",
            "TRIGGER_EARLY_BREAKOUT_CHANNEL",
            "TRIGGER_EARLY_BREAKDOWN_CHANNEL",
            "TRIGGER_1145_EARLY_BREAKOUT",
            "TRIGGER_1148_SQUEEZE_BREAKOUT",
            "TRIGGER_A_EARLY_BODY_BREAKDOWN",
            "TRIGGER_A_SQUEEZE_EXPANSION",
        }
        is_squeeze_long = cls.is_squeeze_breakout(m, "LONG")
        is_squeeze_short = cls.is_squeeze_breakout(m, "SHORT")
        # 🚨 阻斷天花板追多 / 地板追空 (Anti-FOMO Overbought / Oversold Ceiling Block)
        oversold_mult = 1.2 if is_meme else 0.8
        if side == "LONG" and not breakout_priority and not is_squeeze_long and (m.close_price > m.kc_upper + oversold_mult * m.atr or m.quote > m.kc_upper + oversold_mult * m.atr):
            return block("BLOCKED_LONG_OVERBOUGHT_CEILING_FOMO")
        if side == "SHORT" and not breakout_priority and not is_squeeze_short and (m.close_price < m.kc_lower - oversold_mult * m.atr or m.quote < m.kc_lower - oversold_mult * m.atr):
            return block("BLOCKED_SHORT_OVERSOLD_FLOOR_FOMO")

        band_limit = (
            3.0 if breakout_priority
            else 0.8 if big_body_breakout and extreme_over
            else 1.5 if (is_squeeze_long or is_squeeze_short or squeeze_breakout_long)
            else 1.2 if side == "LONG" and cls.is_expansion(m, side)
            else 0.8
        )
        band = m.kc_upper if side == "LONG" else m.kc_lower
        extension = sign * (extreme - band)
        limit = band_limit * distance_atr
        if extension > limit and not math.isclose(extension, limit, rel_tol=1e-12, abs_tol=0):
            return block(f"BLOCKED_{side}_KC_BAND_EXTENSION")
        return GateDecision(True, "FILTER_PASS", "PASS_MEME_ENTRY_FILTERS", details)

    # ─────────────────────────────────────────────────────────────
    # 🟢 開多審查門檻 (Open Long Gate)
    # ─────────────────────────────────────────────────────────────
    @classmethod
    def evaluate_open_long(
        cls,
        m: MarketSnapshot,
        is_in_cooldown: bool = False,
        *,
        allow_early_base_breakout: bool = False,
    ) -> GateDecision:
        flat_bottom_pivot_authorized = (
            is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            and cls.is_bottom_pivot_long(m)
        )
        flat_early_base_authorized = (
            allow_early_base_breakout
            and is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
        )
        # 🚨 第一道最高權限硬鎖：必須交由 MasterOpenGatekeeper 執行一票否決驗證
        top_decision = MasterOpenGatekeeper.validate_open_signal(
            m,
            "LONG",
            is_in_cooldown=is_in_cooldown,
            allow_early_base_breakout=allow_early_base_breakout,
        )
        if not top_decision.can_execute:
            return top_decision

        filtered = cls.evaluate_entry_filters(
            m,
            "LONG",
            is_in_cooldown,
            allow_kc_location_override=flat_bottom_pivot_authorized,
            allow_confirmed_pivot_override=flat_bottom_pivot_authorized,
            allow_early_base_breakout=flat_early_base_authorized,
        )
        if not filtered.can_execute:
            return filtered
        details = filtered.details
        trigger_hit = None
        if cls.is_ma_cross_slope_entry(m, "LONG"):
            trigger_hit = "TRIGGER_B_MA_CROSS"
        elif flat_early_base_authorized:
            trigger_hit = "EARLY_BASE_LONG"
        elif cls.is_bottom_pivot_long(m):
            trigger_hit = "TRIGGER_BOTTOM_PIVOT_CROSS"
        elif cls.is_early_breakout_long(m):
            trigger_hit = "TRIGGER_1145_EARLY_BREAKOUT"
        elif cls.is_squeeze_breakout_long(m):
            trigger_hit = "TRIGGER_1148_SQUEEZE_BREAKOUT"
        elif cls.is_expansion(m, "LONG"):
            trigger_hit = "TRIGGER_A_SQUEEZE_EXPANSION"
        elif cls.is_early_long(m):
            trigger_hit = "TRIGGER_EARLY_0748_BREAKOUT"
        elif cls.is_outer_rail_continuation(m, "LONG"):
            trigger_hit = "TRIGGER_OUTER_RAIL_CONTINUATION_LONG"
        elif (
            m.kc_middle <= m.low_price <= m.kc_middle + 0.35 * m.atr
            and m.ma5_prev > m.ma15_prev and m.ma5_curr > m.ma15_curr
        ):
            trigger_hit = "TRIGGER_B_PULLBACK_KC_MIDDLE_BOUNCE"
        elif m.open_price <= m.ma15_curr < m.close_price:
            trigger_hit = "TRIGGER_C_EARLY_MA15_BREAKOUT"
        elif cls.is_slope_aligned_trend_entry(m, "LONG"):
            trigger_hit = "TRIGGER_ALIGNED_TREND_SLOPES"
        if not trigger_hit:
            trigger_hit = cls.priority_channel(m, "LONG")
        if not trigger_hit and flat_early_base_authorized:
            trigger_hit = "EARLY_BASE_LONG"

        if not trigger_hit:
            return GateDecision(False, "HOLD", "WAIT_VALID_LONG_TRIGGER", details)

        logger.info(f"🚀 [GATE_LONG_PASS] {m.symbol} 全條件審查通過！授權開多 ({trigger_hit})")
        logger.info("[UI_DISPLAY: 買多] symbol=%s trigger=%s stage=CANDIDATE_NOT_FILL", m.symbol, trigger_hit)
        return GateDecision(True, "OPEN_LONG", f"AUTHORIZED_LONG:{trigger_hit}", {**details, "trigger": trigger_hit})

    # ─────────────────────────────────────────────────────────────
    # 🔴 開空審查門檻 (Open Short Gate)
    # ─────────────────────────────────────────────────────────────
    @classmethod
    def evaluate_open_short(
        cls,
        m: MarketSnapshot,
        is_in_cooldown: bool = False,
        *,
        allow_early_base_breakout: bool = False,
    ) -> GateDecision:
        flat_top_pivot_authorized = (
            is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            and cls.is_top_pivot_short(m)
        )
        flat_early_base_authorized = (
            allow_early_base_breakout
            and is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
        )
        # 🚨 第一道最高權限硬鎖：必須交由 MasterOpenGatekeeper 執行一票否決驗證
        top_decision = MasterOpenGatekeeper.validate_open_signal(
            m,
            "SHORT",
            is_in_cooldown=is_in_cooldown,
            allow_early_base_breakout=allow_early_base_breakout,
        )
        if not top_decision.can_execute:
            return top_decision

        filtered = cls.evaluate_entry_filters(
            m,
            "SHORT",
            is_in_cooldown,
            allow_kc_location_override=flat_top_pivot_authorized,
            allow_confirmed_pivot_override=flat_top_pivot_authorized,
            allow_early_base_breakout=flat_early_base_authorized,
        )
        if not filtered.can_execute:
            return filtered
        details = filtered.details
        kc_slope = m.kc_middle - m.kc_middle_prev
        trigger_hit = None
        if cls.is_ma_cross_slope_entry(m, "SHORT"):
            trigger_hit = "TRIGGER_B_MA_CROSS"
        is_top_reversal = cls.is_confirmed_reversal(m, "SHORT")
        if trigger_hit is None:
            if flat_early_base_authorized:
                trigger_hit = "EARLY_BASE_SHORT"
            elif cls.is_top_pivot_short(m):
                trigger_hit = "TRIGGER_TOP_PIVOT_CROSS"
            elif cls.is_big_body_breakout(m, "SHORT"):
                trigger_hit = "TRIGGER_EARLY_BREAKDOWN_CHANNEL"
            elif cls.is_expansion(m, "SHORT"):
                trigger_hit = "TRIGGER_A_EARLY_BODY_BREAKDOWN"
            elif is_top_reversal:
                trigger_hit = "TRIGGER_B_TOP_REVERSAL_CROSS"
            elif (
                m.close_price < m.kc_lower
                and m.quote < m.kc_lower
                and m.close_price < m.open_price
                and (m.kc_middle - m.kc_middle_prev) < 0
                and m.ma15_curr < m.ma15_prev
                and m.ma5_curr < m.ma5_prev
            ):
                trigger_hit = "TRIGGER_B_BREAKDOWN_LOWER_RAIL"
            elif (
                m.close_price < m.kc_lower
                and m.quote < m.kc_lower
                and m.close_price < m.open_price
                and (m.kc_middle - m.kc_middle_prev) < 0
                and m.ma15_curr < m.ma15_prev
            ):
                trigger_hit = "TRIGGER_C_BREAKDOWN_LOWER_RAIL"
            elif cls.is_slope_aligned_trend_entry(m, "SHORT"):
                trigger_hit = "TRIGGER_ALIGNED_TREND_SLOPES"
            elif cls.is_outer_rail_continuation(m, "SHORT"):
                trigger_hit = "TRIGGER_OUTER_RAIL_CONTINUATION_SHORT"

        if not trigger_hit:
            trigger_hit = cls.priority_channel(m, "SHORT")
        if not trigger_hit and flat_early_base_authorized:
            trigger_hit = "EARLY_BASE_SHORT"

        if not trigger_hit:
            return GateDecision(False, "HOLD", "WAIT_VALID_SHORT_TRIGGER", details)

        logger.info(f"🚀 [GATE_SHORT_PASS] {m.symbol} 全條件審查通過！授權開空 ({trigger_hit})")
        logger.info("[UI_DISPLAY: 賣空] symbol=%s trigger=%s stage=CANDIDATE_NOT_FILL", m.symbol, trigger_hit)
        return GateDecision(True, "OPEN_SHORT", f"AUTHORIZED_SHORT:{trigger_hit}", {**details, "trigger": trigger_hit})

    # ─────────────────────────────────────────────────────────────
    # 🛡️ 持倉呼吸與平倉保護審查 (Holding Protection Gate)
    # ─────────────────────────────────────────────────────────────
    @classmethod
    def evaluate_position_exit(
        cls,
        p: PositionSnapshot,
        m: MarketSnapshot,
        candidate_exit_reason: str,
        current_time_ms: float,
        *,
        frame=None,
    ) -> GateDecision:
        details = {
            "symbol": p.symbol, "side": p.side, "bars_held": p.bars_held,
            "peak_roe": p.peak_roe_pct, "reason": candidate_exit_reason,
        }

        def hold(reason):
            logger.info("[VETO_HOLD_%s] symbol=%s reason=%s", p.side, p.symbol, reason)
            if p.side == "SHORT":
                logger.info("[UI_DISPLAY: 續抱] symbol=%s reason=%s", p.symbol, reason)
            return GateDecision(False, "HOLD", reason, details)
        if (p.side not in ("LONG", "SHORT") or p.symbol != m.symbol
                or any(not math.isfinite(v) or v <= 0 for v in (
                    m.atr, m.quote, m.open_price, m.close_price, m.ma5_curr, m.ma15_curr,
                    m.kc_upper, m.kc_lower, m.kc_middle, p.entry_price,
                ))
                or not math.isfinite(p.open_timestamp_ms)
                or not m.kc_lower < m.kc_middle < m.kc_upper):
            return hold("VETO_EXIT_INVALID_DATA")
        from core.symbol_aliases import is_meme_breakout_symbol
        if is_meme_breakout_symbol(p.symbol):
            if candidate_exit_reason == "EXIT_BY_EXTREME_WATERFALL":
                from core.services.exits.abnormal_candle_exit import live_adverse_waterfall_evidence
                evidence = live_adverse_waterfall_evidence({
                    "symbol": p.symbol, "side": p.side, "open_timestamp": p.open_timestamp_ms,
                }, frame, m.quote, now_ms=current_time_ms)
                if evidence is not None:
                    return GateDecision(True, "CLOSE_POSITION", candidate_exit_reason, evidence)
                return hold("VETO_UNCONFIRMED_WATERFALL")
            if candidate_exit_reason == "OPPOSITE_KC_BAND_BREACH":
                return hold("VETO_OPPOSITE_RAIL_REQUIRES_WATERFALL_OR_TRUE_PIVOT")
        # Generic strategies retain their existing band-breach candidate.
        if candidate_exit_reason == "OPPOSITE_KC_BAND_BREACH" and (
            (p.side == "LONG" and m.quote < m.kc_lower)
            or (p.side == "SHORT" and m.quote > m.kc_upper)
        ):
            return GateDecision(True, "CLOSE_POSITION", candidate_exit_reason, details)
        if (not math.isfinite(current_time_ms) or p.open_timestamp_ms < 0
                or current_time_ms < p.open_timestamp_ms
                or (p.open_timestamp_ms > 0 and int(current_time_ms // 60_000) == int(p.open_timestamp_ms // 60_000))
                or p.bars_held < 5 or not m.is_closed):
            return hold("VETO_HOLD_MIN_5_COMPLETED_BARS")
        from core.services.exits.strict_true_pivot import PROFIT_PIVOT_REASONS
        sign = 1 if p.side == "LONG" else -1
        extreme = p.highest_price_since_entry if p.side == "LONG" else p.lowest_price_since_entry
        if math.isfinite(extreme) and extreme > 0:
            gain = sign * (extreme - p.entry_price)
            retreat = sign * (extreme - m.close_price)
            details.update(
                peak_gain_atr=gain / m.atr, retreat_atr=retreat / m.atr,
                trailing_active=gain > 2.5 * m.atr,
                trailing_qualified=gain > 2.5 * m.atr and retreat > 1.5 * m.atr,
            )
        # 🎯 Phase S2 鐵律：當已收線確認真峰谷 (has_confirmed_pivot) 且觸發真峰谷出場時，
        # 不得被 KC 中軌緩衝區 (050_ATR_BUFFER) 或同向 K 棒否決，必須在峰谷及時平倉！
        is_early_confirmed_pivot = (
            p.has_confirmed_pivot
            and candidate_exit_reason in ("EARLY_PIVOT_PEAK_EXIT", "EARLY_PIVOT_VALLEY_EXIT")
            and (
                (p.estimated_net_pnl is not None and math.isfinite(p.estimated_net_pnl) and p.estimated_net_pnl > 0)
                or (p.estimated_net_pnl is None and p.peak_roe_pct > 0 and sign * (m.quote - p.entry_price) > 0)
            )
        )
        if is_early_confirmed_pivot:
            return GateDecision(True, "CLOSE_POSITION", candidate_exit_reason, details)
        if candidate_exit_reason == "EXIT_BY_MA3_KC_RAIL_TURN":
            from core.services.ma3_kc_rail_turn import ma3_kc_rail_turn
            turn = ma3_kc_rail_turn(frame, {
                "side": p.side,
                "open_timestamp": p.open_timestamp_ms,
            })
            if turn is not None:
                return GateDecision(True, "CLOSE_POSITION", candidate_exit_reason, {
                    **details, **turn,
                })
            return hold("VETO_MA3_KC_RAIL_TURN_EVIDENCE_INVALID")
        if sign * (m.close_price - m.kc_middle) >= -0.50 * m.atr:
            return hold(f"VETO_HOLD_{p.side}_050_ATR_BUFFER")
        if sign * (m.close_price - m.open_price) >= 0:
            return hold(f"VETO_HOLD_{p.side}_DIRECTIONAL_CANDLE")
        if sign * (m.ma5_curr - m.ma15_curr) >= 0:
            return hold(f"VETO_HOLD_{p.side}_MA5_MA15_NOT_REVERSED")
        if (not p.has_confirmed_pivot or p.estimated_net_pnl is None
                or not math.isfinite(p.estimated_net_pnl) or p.estimated_net_pnl <= 0):
            return hold("VETO_HOLD_TRUE_PIVOT_AND_POSITIVE_NET_REQUIRED")
        if candidate_exit_reason not in PROFIT_PIVOT_REASONS:
            return hold("VETO_HOLD_EXIT_AUTHORITY_REQUIRED")
        return GateDecision(True, "CLOSE_POSITION", candidate_exit_reason, details)


class MasterOpenGatekeeper(MasterGateFunnel):
    """Master Open Gatekeeper enforcing Multi-Bar Structure Verification (HL / LH),
    Breakout Verification Gate (True Breakout vs Overbought/Oversold Trap),
    Trend Direction Lock, and Anti-Oversold/Overbought FOMO hard blocks."""

    @staticmethod
    def extract_multi_bar_swing_points(closed_df: Optional[pd.DataFrame]) -> Dict[str, Optional[float]]:
        """從多根已收線 K 棒拉遠提取波段峰谷結構與 KC 通道寬度特徵。"""
        result: Dict[str, Optional[float]] = {
            "current_swing_low": None,
            "prev_swing_low": None,
            "current_swing_high": None,
            "prev_swing_high": None,
            "kc_width_prev": None,
            "kc_width_ma5": None,
            "kc_lower_prev": None,
            "kc_upper_prev": None,
            "kc_width_20_mean": None,
            "bb_lower": None,
            "bb_upper": None,
            "bandwidth": None,
        }
        if closed_df is None or not isinstance(closed_df, pd.DataFrame) or len(closed_df) < 2:
            return result
        try:
            if "close" in closed_df.columns:
                c_series = closed_df["close"].astype(float)
                if len(c_series) >= 20:
                    roll_mid = c_series.rolling(20).mean()
                    roll_std = c_series.rolling(20).std()
                    bb_up = roll_mid + (roll_std * 2.0)
                    bb_low = roll_mid - (roll_std * 2.0)
                    bw = (bb_up - bb_low) / roll_mid.replace(0, np.nan)
                    result["bb_lower"] = float(bb_low.iloc[-1]) if pd.notna(bb_low.iloc[-1]) else None
                    result["bb_upper"] = float(bb_up.iloc[-1]) if pd.notna(bb_up.iloc[-1]) else None
                    result["bandwidth"] = float(bw.iloc[-1]) if pd.notna(bw.iloc[-1]) else None
            if "kc_upper" in closed_df.columns and "kc_lower" in closed_df.columns:
                widths = closed_df["kc_upper"].astype(float) - closed_df["kc_lower"].astype(float)
                result["kc_width_prev"] = float(widths.iloc[-2])
                result["kc_lower_prev"] = float(closed_df["kc_lower"].iloc[-2])
                result["kc_upper_prev"] = float(closed_df["kc_upper"].iloc[-2])
                if len(widths) >= 20:
                    result["kc_width_20_mean"] = float(widths.iloc[-20:].mean())
                elif len(widths) >= 2:
                    result["kc_width_20_mean"] = float(widths.mean())
                if len(widths) >= 6:
                    result["kc_width_ma5"] = float(widths.iloc[-6:-1].mean())
                elif len(widths) >= 2:
                    result["kc_width_ma5"] = float(widths.iloc[:-1].mean())
            if len(closed_df) >= 8:
                lows = closed_df["low"].astype(float)
                highs = closed_df["high"].astype(float)
                split_idx = max(3, len(closed_df) // 2)
                prev_lows = lows.iloc[:-split_idx]
                curr_lows = lows.iloc[-split_idx:]
                prev_highs = highs.iloc[:-split_idx]
                curr_highs = highs.iloc[-split_idx:]
                if len(prev_lows) > 0 and len(curr_lows) > 0:
                    result["prev_swing_low"] = float(prev_lows.min())
                    result["current_swing_low"] = float(curr_lows.min())
                    result["prev_swing_high"] = float(prev_highs.max())
                    result["current_swing_high"] = float(curr_highs.max())
        except Exception:
            pass
        return result

    @classmethod
    def verify_breakout_authenticity(
        cls,
        m: MarketSnapshot,
        side: str,
        *,
        kc_width_ma5: Optional[float] = None,
        kc_width_prev: Optional[float] = None,
        kc_lower_prev: Optional[float] = None,
        current_swing_low: Optional[float] = None,
        prev_swing_low: Optional[float] = None,
        current_swing_high: Optional[float] = None,
        prev_swing_high: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """
        🔍 破軌真偽識別模組 (Breakout Verification Gate)：
        區分穿透 KC 軌道是【真趨勢爆發起點】還是【超買/超賣末端陷阱】：

        ⚡ 一、 做多：識別「真多頭爆發起點」(True Bullish Breakout)
        當 1m 收線 (is_bar_closed == True) 且價格突破 KC 上軌 (close_price > kc_upper) 時，必須滿足：
        1. 【通道張口驗證】：(KC_Upper - KC_Lower) > 1.2 * KC_Width_MA5 (或 > 1.25 * KC_Width_prev)
        2. 【均線斜率驗證】：(MA5_curr - MA5_prev) >= 0.15 * ATR 且 MA5 >= MA15
        3. 【大結構底底高】：Current_Swing_Low > Prev_Swing_Low
        🚨 若通道未張口、MA5 無斜率或大結構破位，100% 認定為天花板超買陷阱，阻斷開多！

        🛡️ 二、 做空：阻斷「超賣末端陷阱/地板空」(Anti-Oversold Trap Gate)
        當評估做空（尤其價格跌破 KC 下軌 close_price < kc_lower）時，出現任一特徵即 100% 阻斷 OPEN_SHORT：
        1. 【長下影線否決】：(min(open, close) - low) >= 0.4 * ATR
        2. 【方向證據】：KC 中軌／MACRO 趨勢可作為訊號品質輸入，不由介面標籤單向封鎖方向
        3. 【通道平走否決】：KC 通道未拉開張口，或 MA5 斜率趨近走平 ((ma5_prev - ma5_curr) < 0.15 * ATR)
        """
        normalized = str(side or "").upper()
        kc_width_curr = m.kc_upper - m.kc_lower
        w_ma5 = kc_width_ma5 if kc_width_ma5 is not None else m.kc_width_ma5
        w_prev = kc_width_prev if kc_width_prev is not None else m.kc_width_prev
        l_prev = kc_lower_prev if kc_lower_prev is not None else m.kc_lower_prev
        curr_sl = current_swing_low if current_swing_low is not None else m.current_swing_low
        prev_sl = prev_swing_low if prev_swing_low is not None else m.prev_swing_low
        curr_sh = current_swing_high if current_swing_high is not None else m.current_swing_high
        prev_sh = prev_swing_high if prev_swing_high is not None else m.prev_swing_high

        if normalized in ("LONG", "OPEN_LONG"):
            if curr_sl is not None and prev_sl is not None and curr_sl <= prev_sl:
                return False, "BLOCKED_LONG_MULTI_BAR_STRUCTURE_NOT_HL"
            if m.close_price > m.kc_upper:
                # 1. 通道張口驗證
                if w_ma5 is not None and w_ma5 > 0:
                    if kc_width_curr <= 1.2 * w_ma5 and not math.isclose(kc_width_curr, 1.2 * w_ma5, rel_tol=1e-9):
                        return False, "BLOCKED_LONG_BREAKOUT_CHANNEL_NOT_EXPANDING"
                elif w_prev is not None and w_prev > 0:
                    if kc_width_curr <= 1.25 * w_prev and not math.isclose(kc_width_curr, 1.25 * w_prev, rel_tol=1e-9):
                        return False, "BLOCKED_LONG_BREAKOUT_CHANNEL_NOT_EXPANDING"
                # 2. 均線斜率驗證：(MA5_curr - MA5_prev) >= 0.15 * ATR 且 MA5 >= MA15
                ma5_slope = m.ma5_curr - m.ma5_prev
                if ma5_slope < 0.15 * m.atr and not math.isclose(ma5_slope, 0.15 * m.atr, rel_tol=1e-9):
                    return False, "BLOCKED_LONG_BREAKOUT_MA5_SLOPE_WEAK"
                if m.ma5_curr < m.ma15_curr and not math.isclose(m.ma5_curr, m.ma15_curr, rel_tol=1e-9):
                    return False, "BLOCKED_LONG_MA5_NOT_ABOVE_MA15"
            return True, "PASS_TRUE_BULLISH_BREAKOUT"

        if normalized in ("SHORT", "OPEN_SHORT"):
            # 1. 標頭單向否決：標頭為 KC 向上時 100% 阻斷開空
            if m.kc_middle >= m.kc_middle_prev:
                return False, "BLOCKED_SHORT_ON_BULLISH_TREND"
            if str(m.macro_trend).upper() == "BULLISH":
                return False, "BLOCKED_SHORT_MACRO_TREND_CONFLICT"
            if curr_sh is not None and prev_sh is not None and curr_sh >= prev_sh:
                return False, "BLOCKED_SHORT_MULTI_BAR_STRUCTURE_NOT_LH"
            # 2. 長下影線否決：(min(open, close) - low) >= 0.4 * ATR (妖幣採用 meme_distance_atr 避免微幅跳價誤殺)
            from core.symbol_aliases import is_meme_breakout_symbol
            effective_atr = meme_distance_atr(m.symbol, m.atr) if is_meme_breakout_symbol(m.symbol) else m.atr
            lower_wick = min(m.open_price, m.close_price) - m.low_price
            if lower_wick >= 0.4 * effective_atr or math.isclose(lower_wick, 0.4 * effective_atr, rel_tol=1e-9):
                return False, "BLOCKED_SHORT_LONG_LOWER_WICK_V_TRAP"
            # 3. 跌破下軌時之通道張口與均線斜率審查
            if m.close_price < m.kc_lower:
                if w_ma5 is not None and w_ma5 > 0:
                    if kc_width_curr <= 1.2 * w_ma5 and not math.isclose(kc_width_curr, 1.2 * w_ma5, rel_tol=1e-9):
                        return False, "BLOCKED_SHORT_BREAKDOWN_CHANNEL_FLAT_OR_NARROW"
                elif w_prev is not None and w_prev > 0:
                    if kc_width_curr <= 1.2 * w_prev and not math.isclose(kc_width_curr, 1.2 * w_prev, rel_tol=1e-9):
                        return False, "BLOCKED_SHORT_BREAKDOWN_CHANNEL_FLAT_OR_NARROW"
                if l_prev is not None and m.kc_lower >= l_prev:
                    return False, "BLOCKED_SHORT_BREAKDOWN_CHANNEL_FLAT_OR_NARROW"
                from core.symbol_aliases import is_meme_breakout_symbol
                is_fresh_non_meme_breakdown = (
                    (not is_meme_breakout_symbol(m.symbol) or cls.is_big_body_breakout(m, "SHORT"))
                    and w_ma5 is None and w_prev is None and l_prev is None
                    and m.open_price > m.kc_lower > m.close_price
                    and m.ma5_curr < m.ma5_prev
                    and m.ma15_curr < m.ma15_prev
                    and m.kc_middle < m.kc_middle_prev
                )
                ma5_down_slope = m.ma5_prev - m.ma5_curr
                if not is_fresh_non_meme_breakdown and ma5_down_slope < 0.15 * m.atr and not math.isclose(ma5_down_slope, 0.15 * m.atr, rel_tol=1e-9):
                    return False, "BLOCKED_SHORT_BREAKDOWN_MA5_SLOPE_WEAK"
            return True, "PASS_TRUE_BEARISH_BREAKDOWN"

        return False, "VETO_INVALID_ENTRY_SIDE"

    @classmethod
    def can_execute_entry(
        cls,
        m: MarketSnapshot,
        side: str,
        is_in_cooldown: bool = False,
        *,
        allow_early_base_breakout: bool = False,
        current_swing_low: Optional[float] = None,
        prev_swing_low: Optional[float] = None,
        current_swing_high: Optional[float] = None,
        prev_swing_high: Optional[float] = None,
        kc_width_ma5: Optional[float] = None,
        kc_width_prev: Optional[float] = None,
        kc_lower_prev: Optional[float] = None,
        has_position: Optional[bool] = None,
        position_side: Optional[str] = None,
        position_size: Optional[float] = None,
        position: Optional[Dict[str, Any]] = None,
        frame: Optional[pd.DataFrame] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Unified entry prefilter interface returning (can_execute, reason, details)."""
        decision = cls.validate_open_signal(
            m,
            side,
            is_in_cooldown=is_in_cooldown,
            allow_early_base_breakout=allow_early_base_breakout,
            current_swing_low=current_swing_low,
            prev_swing_low=prev_swing_low,
            current_swing_high=current_swing_high,
            prev_swing_high=prev_swing_high,
            kc_width_ma5=kc_width_ma5,
            kc_width_prev=kc_width_prev,
            kc_lower_prev=kc_lower_prev,
            has_position=has_position,
            position_side=position_side,
            position_size=position_size,
            position=position,
            frame=frame,
        )
        return decision.can_execute, decision.reason, decision.details

    @classmethod
    def validate_open_signal(
        cls,
        m: MarketSnapshot,
        side: str,
        is_in_cooldown: bool = False,
        *,
        allow_early_base_breakout: bool = False,
        current_swing_low: Optional[float] = None,
        prev_swing_low: Optional[float] = None,
        current_swing_high: Optional[float] = None,
        prev_swing_high: Optional[float] = None,
        kc_width_ma5: Optional[float] = None,
        kc_width_prev: Optional[float] = None,
        kc_lower_prev: Optional[float] = None,
        has_position: Optional[bool] = None,
        position_side: Optional[str] = None,
        position_size: Optional[float] = None,
        position: Optional[Dict[str, Any]] = None,
        frame: Optional[pd.DataFrame] = None,
    ) -> GateDecision:
        normalized = str(side or "").upper()
        extracted = cls.extract_multi_bar_swing_points(frame) if frame is not None else {}
        curr_sl = (
            current_swing_low
            if current_swing_low is not None
            else (m.current_swing_low if m.current_swing_low is not None else extracted.get("current_swing_low"))
        )
        prev_sl = (
            prev_swing_low
            if prev_swing_low is not None
            else (m.prev_swing_low if m.prev_swing_low is not None else extracted.get("prev_swing_low"))
        )
        curr_sh = (
            current_swing_high
            if current_swing_high is not None
            else (m.current_swing_high if m.current_swing_high is not None else extracted.get("current_swing_high"))
        )
        prev_sh = (
            prev_swing_high
            if prev_swing_high is not None
            else (m.prev_swing_high if m.prev_swing_high is not None else extracted.get("prev_swing_high"))
        )
        w_ma5 = (
            kc_width_ma5
            if kc_width_ma5 is not None
            else (m.kc_width_ma5 if m.kc_width_ma5 is not None else extracted.get("kc_width_ma5"))
        )
        w_prev = (
            kc_width_prev
            if kc_width_prev is not None
            else (m.kc_width_prev if m.kc_width_prev is not None else extracted.get("kc_width_prev"))
        )
        l_prev = (
            kc_lower_prev
            if kc_lower_prev is not None
            else (m.kc_lower_prev if m.kc_lower_prev is not None else extracted.get("kc_lower_prev"))
        )
        pos_qty = float(position_size if position_size is not None else m.position_size or 0.0)
        pos_side = str(position_side if position_side is not None else (m.position_side or "")).upper()
        if isinstance(position, dict):
            pos_qty = max(
                pos_qty,
                abs(float(position.get("qty") or position.get("amount") or position.get("size") or 0.0)),
            )
            if not pos_side and position.get("side"):
                pos_side = str(position.get("side")).upper()
        already_holding = bool(
            (has_position is True)
            or m.has_position
            or pos_qty > 0.0
            or pos_side in ("LONG", "SHORT", "OPEN_LONG", "OPEN_SHORT")
        )
        details: Dict[str, Any] = {
            "symbol": m.symbol,
            "quote": m.quote,
            "macro": m.macro_trend,
            "current_swing_low": curr_sl,
            "prev_swing_low": prev_sl,
            "current_swing_high": curr_sh,
            "prev_swing_high": prev_sh,
            "kc_width_curr": m.kc_upper - m.kc_lower,
            "kc_width_ma5": w_ma5,
            "kc_width_prev": w_prev,
            "has_position": already_holding,
            "position_side": pos_side or None,
            "position_size": pos_qty,
        }
        # 🛡️ 零重複開倉硬鎖 (Anti-Pyramiding / Anti-Duplicate Entry Lock)：
        # 當系統已持有同向部位 (如已持有 OPEN_LONG 多單) 時，100% 傳回 False 阻斷任何二次開倉/半山腰追高加碼請求！
        target_side = "LONG" if normalized in ("LONG", "OPEN_LONG") else ("SHORT" if normalized in ("SHORT", "OPEN_SHORT") else "")
        opposite_held = bool(
            already_holding
            and pos_side in ("LONG", "SHORT", "OPEN_LONG", "OPEN_SHORT")
            and (
                (target_side == "LONG" and pos_side in ("SHORT", "OPEN_SHORT"))
                or (target_side == "SHORT" and pos_side in ("LONG", "OPEN_LONG"))
            )
        )
        if already_holding and not opposite_held:
            if normalized in ("LONG", "OPEN_LONG"):
                return GateDecision(False, "HOLD", "BLOCKED_DUPLICATE_LONG_POSITION_ALREADY_HELD", details)
            if normalized in ("SHORT", "OPEN_SHORT"):
                return GateDecision(False, "HOLD", "BLOCKED_DUPLICATE_SHORT_POSITION_ALREADY_HELD", details)
            return GateDecision(False, "HOLD", "BLOCKED_ALREADY_HOLDING_POSITION", details)

        w_20 = (
            extracted.get("kc_width_20_mean")
            if extracted.get("kc_width_20_mean") is not None
            else (w_ma5 if w_ma5 is not None else w_prev)
        )
        # =========================================================================
        # Shared 12-bar MA/KC consolidation evidence precedes directional entries.
        kc_width_curr = m.kc_upper - m.kc_lower
        from core.symbol_aliases import is_meme_breakout_symbol as _is_meme_gate_sym
        _is_meme = _is_meme_gate_sym(m.symbol)

        # =========================================================================
        # 🛡️ 一、 做空開倉 (OPEN_SHORT) 100% 一票否決鐵律 (Red Candle & MA Alignment Lock)
        # =========================================================================
        if normalized in ("SHORT", "OPEN_SHORT"):
            # 1. 【100% 必須等待 1m K 棒收盤 (is_bar_closed == True)】
            if not m.is_closed:
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_BAR_NOT_CLOSED", details)

            # Peak closes are exit-only; they never authorize a same-candle short flip.
            is_true_peak_rail_turn_short = False

            # 2. 【100% 必須為實體紅 K (陰線, close_price < open_price 且 quote < open_price)】
            #    🚨【綠 K 陽線一票否決】：若當根 K 棒為陽線 (close_price >= open_price 或 quote >= open_price)，
            #    【100% 傳回 False 一票否決】！絕對封鎖在綠 K 暴衝或 V 轉反彈途中逆勢摸頂開空！
            is_flat_doji_short = (
                _is_meme
                and math.isfinite(m.atr) and m.atr > 0
                and abs(m.close_price - m.open_price) <= 0.08 * m.atr
                and m.quote <= m.open_price
                and m.ma5_curr < m.ma15_curr
            )
            if (m.close_price > m.open_price or m.quote > m.open_price) and not is_flat_doji_short:
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_DIRECTIONAL_CANDLE", details)
            if not _is_meme and (m.close_price >= m.open_price or m.quote >= m.open_price):
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_DIRECTIONAL_CANDLE", details)

            # 3. 【MA5 必須在 MA15 下方 (ma5_curr < ma15_curr) 且向下發散】
            #    🚨【鐵律】：開空單時 MA5 必須在 MA15 下方（或當根剛死叉跌破且滿足交叉斜率），且收盤價嚴格低於 MA5！
            #    ⚡【豁免】：真峰頂 KC 外軌轉向反手豁免 MA5 位置限制（KC 上軌剛轉下，MA5 滯後尚未穿越正常）
            if not is_true_peak_rail_turn_short:
                if m.ma5_curr >= m.ma15_curr and not cls.is_ma_cross_slope_entry(m, "SHORT"):
                    return GateDecision(False, "HOLD", "BLOCKED_SHORT_MA5_NOT_BELOW_MA15", details)
                if m.ma5_curr >= m.ma5_prev:
                    return GateDecision(False, "HOLD", "BLOCKED_SHORT_MA5_SLOPE_TOO_FLAT", details)
                if m.close_price >= m.ma5_curr:
                    return GateDecision(False, "HOLD", "BLOCKED_SHORT_CLOSE_NOT_BELOW_MA5", details)

            # 3.1 【均線空頭動能】：MA3 < MA5 < MA15 呈空頭發散
            if not is_true_peak_rail_turn_short:
                if m.ma3_curr > 0 and m.ma5_curr > 0 and m.ma15_curr > 0:
                    if not (m.ma3_curr < m.ma5_curr < m.ma15_curr):
                        return GateDecision(False, "HOLD", "BLOCKED_SHORT_MA3_MA5_MA15_NOT_BEARISH_ALIGNED", details)

            # 3.2 【KC 通道空間過濾（嚴禁谷底殺空）】：
            # 收盤價必須位於 KC 中軌之下，且距離 KC 下軌仍有至少 25% 的通道下半部空間
            # (Close - KC_Lower) / (KC_Mid - KC_Lower) >= 0.25
            half_lower_space = m.kc_middle - m.kc_lower
            if half_lower_space > 0 and not is_true_peak_rail_turn_short:
                kc_pos_ratio_short = (m.close_price - m.kc_lower) / half_lower_space
                min_room = minimum_kc_half_channel_room_ratio(m.symbol)
                if m.close_price >= m.kc_middle or m.close_price <= m.kc_lower or kc_pos_ratio_short < min_room:
                    return GateDecision(
                        False, "HOLD", f"BLOCKED_SHORT_INSUFFICIENT_KC_LOWER_SPACE_{int(min_room * 100)}PCT",
                        {**details, "kc_position_ratio": f"{kc_pos_ratio_short * 100:.1f}%"}
                    )

            # 4. 【KC 中軌向上 100% 絕對禁止開空（最高鐵律）】：
            #    只要 KC 中軌向上 (kc_middle >= kc_middle_prev) 或 棕色 MA15 斜率向上 (ma15_curr > ma15_prev)，
            #    【100% 傳回 False 阻斷開空】！絕不允許在中軌向上升浪中逆勢伸手接刀！
            #    ⚡【豁免】：真峰頂 KC 外軌轉向（KC 上軌已轉下）豁免 KC 中軌滯後尚未下彎的阻斷
            flat_top_pivot_authorized = (
                is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
                and cls.is_top_pivot_short(m)
            )
            flat_early_base_short_authorized = (
                allow_early_base_breakout
                and is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            )
            if m.kc_middle >= m.kc_middle_prev and not (flat_top_pivot_authorized or flat_early_base_short_authorized or is_true_peak_rail_turn_short):
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_ON_BULLISH_TREND", details)
            # MA15 斜率與強勢破位容差審查 (多單/空單對稱，允許最多 0.05 ATR 滯後慣性)
            if not is_true_peak_rail_turn_short:
                is_strong_breakdown = (
                    m.is_closed
                    and m.open_price >= m.kc_middle and m.close_price < m.kc_middle
                    and m.ma5_curr < m.ma15_curr
                    and m.ma5_curr < m.ma5_prev
                    and (m.ma15_curr - m.ma5_curr) >= (m.ma15_prev - m.ma5_prev)
                    and (cls.is_big_body_breakout(m, "SHORT") or cls.is_squeeze_breakout(m, "SHORT") or (m.open_price - m.close_price >= 0.20 * m.atr))
                )
                ma15_up_slope = m.ma15_curr - m.ma15_prev
                ma15_tolerance = 0.05 * m.atr
                if ma15_up_slope > 0:
                    if not (is_strong_breakdown and (ma15_up_slope <= ma15_tolerance or math.isclose(ma15_up_slope, ma15_tolerance, rel_tol=1e-9, abs_tol=0))):
                        return GateDecision(False, "HOLD", "BLOCKED_SHORT_BY_MA15_UPWARD_SLOPE", details)

            # 6. 結構審查 (頂頂低 LH) 與長下影天地針過濾
            if curr_sh is not None and prev_sh is not None and curr_sh >= prev_sh and not is_true_peak_rail_turn_short:
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_MULTI_BAR_STRUCTURE_NOT_LH", details)
            from core.symbol_aliases import is_meme_breakout_symbol
            effective_atr = meme_distance_atr(m.symbol, m.atr) if is_meme_breakout_symbol(m.symbol) else m.atr
            lower_wick = min(m.open_price, m.close_price) - m.low_price
            candle_span = m.high_price - m.low_price
            body_size = abs(m.close_price - m.open_price)
            lower_wick_ratio = lower_wick / (candle_span + 1e-8)
            lower_wick_body_ratio = lower_wick / (body_size + 1e-8)
            is_tiny_body = (math.isfinite(m.atr) and m.atr > 0 and body_size < 0.15 * m.atr) or body_size == 0
            is_cross_aligned_short = cls.is_ma_cross_slope_entry(m, "SHORT") or cls.is_slope_aligned_trend_entry(m, "SHORT")
            if not is_cross_aligned_short:
                max_body_ratio = 1.35 if (_is_meme and not is_tiny_body) else 0.70
                max_span_ratio = 0.58 if (_is_meme and not is_tiny_body) else 0.40
                atr_threshold = (0.75 if _is_meme else 0.4) * effective_atr
                if (lower_wick >= atr_threshold or math.isclose(lower_wick, atr_threshold, rel_tol=1e-9)
                    or lower_wick_ratio > max_span_ratio
                    or lower_wick_body_ratio > max_body_ratio):
                    return GateDecision(False, "HOLD", "BLOCKED_SHORT_LONG_LOWER_WICK_V_TRAP", details)

            # 7. 破軌真偽檢驗 (通道張口、均線斜率等)
            breakout_ok, breakout_reason = cls.verify_breakout_authenticity(
                m,
                "SHORT",
                kc_width_ma5=w_ma5,
                kc_width_prev=w_prev,
                kc_lower_prev=l_prev,
                current_swing_high=curr_sh,
                prev_swing_high=prev_sh,
            )
            if not breakout_ok:
                return GateDecision(False, "HOLD", breakout_reason, details)

            # 8. 【KC 下軌超賣區與布林下軌防追空】：
            #    真正地板追空是指收盤價或最新價已大幅跌出 KC 下軌之外 (close < kc_lower - 0.8 * atr)
            #    且非新鮮破軌或延續行情。
            #    注意：下軌附近或剛破下軌是正常開空點，絕不可將 kc_lower + 0.3 * atr 誤判為超賣！
            is_fresh_breakdown = (
                (
                    (m.open_price >= m.kc_lower and m.close_price < m.kc_lower)
                    or (m.close_price < m.open_price and (m.kc_lower - m.close_price) <= (1.2 if _is_meme else 0.8) * m.atr)
                )
                and m.ma5_curr < m.ma5_prev
                and m.ma15_curr <= m.ma15_prev
                and m.kc_middle <= m.kc_middle_prev
            )
            is_squeeze_short = cls.is_squeeze_breakout(m, "SHORT")
            oversold_band = m.kc_lower - (1.2 if _is_meme else 0.8) * m.atr
            bb_low = extracted.get("bb_lower")
            if not _is_meme and not is_fresh_breakdown and not is_squeeze_short and bb_low is not None and math.isfinite(bb_low) and m.close_price < bb_low - 0.3 * m.atr:
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_BB_LOWER_OVERSOLD_FLOOR", {**details, "bb_lower": bb_low, "close": m.close_price})
            if not is_fresh_breakdown and not is_squeeze_short and (m.close_price < oversold_band or m.quote < oversold_band):
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_OVERSOLD_FLOOR_FOMO", details)

            # 呼叫底層詳細漏斗驗證觸發點 (免除重複 validate_open_signal 迴圈)
            filtered = cls.evaluate_entry_filters(
                m,
                "SHORT",
                is_in_cooldown,
                allow_early_base_breakout=allow_early_base_breakout,
            )
            if not filtered.can_execute:
                return filtered

            # 舊開空漏斗（若通過一票否決與空間過濾驗證，則進一步驗證細節觸發點）
            if (
                m.is_closed
                and not is_in_cooldown
                and m.kc_middle < m.kc_middle_prev
                and m.ma15_curr <= m.ma15_prev
                and str(m.macro_trend).upper() != "BULLISH"
                and (curr_sh is None or prev_sh is None or curr_sh < prev_sh)
                and m.close_price < m.open_price
                and m.close_price < m.ma5_curr
                and m.ma5_curr < m.ma5_prev
                and m.ma5_curr < m.ma15_curr
                and m.close_price > oversold_band
                and m.ma_cross_count_8 < 3
            ):
                return GateDecision(
                    True,
                    "OPEN_SHORT",
                    "AUTHORIZED_SHORT:TRIGGER_KC_DOWN_MA5_TURN_SHORT",
                    {**details, "trigger": "TRIGGER_KC_DOWN_MA5_TURN_SHORT"},
                )
            kc_slope = m.kc_middle - m.kc_middle_prev
            trigger_hit = None
            is_top_reversal = (
                ((m.ma5_prev >= m.kc_middle_prev and m.ma5_curr < m.kc_middle)
                 or (m.ma5_prev >= m.ma15_prev and m.ma5_curr < m.ma15_curr))
                and (m.close_price < m.open_price)
                and (kc_slope < 0)
            )
            if flat_early_base_short_authorized:
                trigger_hit = "EARLY_BASE_SHORT"
            elif cls.is_top_pivot_short(m):
                trigger_hit = "TRIGGER_TOP_PIVOT_CROSS"
            elif cls.is_big_body_breakout(m, "SHORT"):
                trigger_hit = "TRIGGER_EARLY_BREAKDOWN_CHANNEL"
            elif cls.is_expansion(m, "SHORT"):
                trigger_hit = "TRIGGER_A_EARLY_BODY_BREAKDOWN"
            elif is_top_reversal:
                trigger_hit = "TRIGGER_B_TOP_REVERSAL_CROSS"
            elif (
                m.close_price < m.kc_lower
                and m.quote < m.kc_lower
                and m.close_price < m.open_price
                and (m.kc_middle - m.kc_middle_prev) < 0
                and m.ma15_curr < m.ma15_prev
                and m.ma5_curr < m.ma5_prev
            ):
                trigger_hit = "TRIGGER_B_BREAKDOWN_LOWER_RAIL"
            elif cls.is_slope_aligned_trend_entry(m, "SHORT"):
                trigger_hit = "TRIGGER_ALIGNED_TREND_SLOPES"
            elif cls.is_outer_rail_continuation(m, "SHORT"):
                trigger_hit = "TRIGGER_OUTER_RAIL_CONTINUATION_SHORT"

            if not trigger_hit:
                trigger_hit = cls.priority_channel(m, "SHORT")
            if not trigger_hit and flat_early_base_short_authorized:
                trigger_hit = "EARLY_BASE_SHORT"

            if not trigger_hit:
                return GateDecision(False, "HOLD", "WAIT_VALID_SHORT_TRIGGER", details)

            logger.info(f"🚀 [GATE_SHORT_PASS] {m.symbol} 全條件審查通過！授權開空 ({trigger_hit})")
            logger.info("[UI_DISPLAY: 賣空] symbol=%s trigger=%s stage=CANDIDATE_NOT_FILL", m.symbol, trigger_hit)
            return GateDecision(True, "OPEN_SHORT", f"AUTHORIZED_SHORT:{trigger_hit}", {**details, "trigger": trigger_hit})

        # =========================================================================
        # 🛡️ 二、 做多開倉 (OPEN_LONG) 100% 一票否決鐵律 (Green Candle Lock)
        # =========================================================================
        if normalized in ("LONG", "OPEN_LONG"):
            # 1. 【100% 必須等待 1m K 棒收盤 (is_bar_closed == True)】
            if not m.is_closed:
                return GateDecision(False, "HOLD", "BLOCKED_LONG_BAR_NOT_CLOSED", details)

            # Valley closes are exit-only; a later stable bullish close must qualify normally.
            is_true_valley_rail_turn_long = False

            # 2. 【100% 必須為實體綠 K (陽線, close_price > open_price)】
            #    🚨【紅 K 陰線一票否決】：若當根 K 棒為紅 K (陰線, close_price <= open_price)，【100% 嚴禁發送買多 API】！
            is_flat_doji_long = (
                _is_meme
                and math.isfinite(m.atr) and m.atr > 0
                and abs(m.close_price - m.open_price) <= 0.08 * m.atr
                and m.quote >= m.open_price
                and m.ma5_curr > m.ma15_curr
            )
            if (m.close_price < m.open_price or m.quote < m.open_price) and not is_flat_doji_long:
                return GateDecision(False, "HOLD", "BLOCKED_LONG_DIRECTIONAL_CANDLE", details)
            if not _is_meme and (m.close_price <= m.open_price or m.quote <= m.open_price):
                return GateDecision(False, "HOLD", "BLOCKED_LONG_DIRECTIONAL_CANDLE", details)

            # 3. 【MA5 必須在 MA15 上方 (ma5_curr > ma15_curr) 且向上拐頭 (ma5_curr > ma5_prev)】
            #    🚨【鐵律】：開多單時 MA5 必須在 MA15 上方（或當根剛金叉突破且滿足交叉斜率），且收盤價嚴格站上 MA5！
            #    ⚡【豁免】：真谷底 KC 外軌轉向反手豁免 MA5 位置限制（KC 下軌剛轉上，MA5 滯後尚未穿越正常）
            if not is_true_valley_rail_turn_long:
                if m.ma5_curr <= m.ma15_curr and not cls.is_ma_cross_slope_entry(m, "LONG"):
                    return GateDecision(False, "HOLD", "BLOCKED_LONG_MA5_NOT_ABOVE_MA15", details)
                if m.ma5_curr <= m.ma5_prev:
                    return GateDecision(False, "HOLD", "BLOCKED_LONG_MA5_SLOPE_TOO_FLAT", details)
                if m.close_price <= m.ma5_curr:
                    return GateDecision(False, "HOLD", "BLOCKED_LONG_CLOSE_NOT_ABOVE_MA5", details)

            # 3.1 【均線多頭動能】：MA3 > MA5 > MA15 呈多頭發散
            if not is_true_valley_rail_turn_long:
                if m.ma3_curr > 0 and m.ma5_curr > 0 and m.ma15_curr > 0:
                    if not (m.ma3_curr > m.ma5_curr > m.ma15_curr):
                        return GateDecision(False, "HOLD", "BLOCKED_LONG_MA3_MA5_MA15_NOT_BULLISH_ALIGNED", details)

            # 3.2 【KC 通道空間過濾（嚴禁峰頂追多）】：
            # 收盤價必須位於 KC 中軌之上，且距離 KC 上軌仍有至少 25% 的通道上半部空間
            # (KC_Upper - Close) / (KC_Upper - KC_Mid) >= 0.25
            half_upper_space = m.kc_upper - m.kc_middle
            if half_upper_space > 0 and not is_true_valley_rail_turn_long:
                kc_pos_ratio_long = (m.kc_upper - m.close_price) / half_upper_space
                min_room = minimum_kc_half_channel_room_ratio(m.symbol)
                if m.close_price <= m.kc_middle or m.close_price >= m.kc_upper or kc_pos_ratio_long < min_room:
                    return GateDecision(
                        False, "HOLD", f"BLOCKED_LONG_INSUFFICIENT_KC_UPPER_SPACE_{int(min_room * 100)}PCT",
                        {**details, "kc_position_ratio": f"{kc_pos_ratio_long * 100:.1f}%"}
                    )

            # 4. 順勢與結構過濾：中軌向上、非空頭標頭、底底高 (HL)
            #    ⚡【豁免】：真谷底 KC 外軌轉向（KC 下軌已轉上）豁免 KC 中軌滯後尚未上彎的阻斷與 BEARISH macro_trend
            flat_bottom_pivot_authorized = (
                is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
                and cls.is_bottom_pivot_long(m)
            )
            flat_early_base_long_authorized = (
                allow_early_base_breakout
                and is_kc_middle_flat(m.kc_middle, m.kc_middle_prev, m.atr)
            )
            if m.kc_middle <= m.kc_middle_prev and not (flat_bottom_pivot_authorized or flat_early_base_long_authorized or is_true_valley_rail_turn_long):
                return GateDecision(False, "HOLD", "BLOCKED_LONG_ON_BEARISH_TREND", details)
            if str(m.macro_trend).upper() == "BEARISH" and not is_true_valley_rail_turn_long:
                return GateDecision(False, "HOLD", "BLOCKED_LONG_MACRO_TREND_CONFLICT", details)
            # MA15 斜率與強勢破位容差審查 (多單對稱，允許最多 0.05 ATR 滯後慣性)
            if not is_true_valley_rail_turn_long:
                is_strong_breakout = (
                    m.is_closed
                    and m.open_price <= m.kc_middle and m.close_price > m.kc_middle
                    and m.ma5_curr > m.ma15_curr
                    and m.ma5_curr > m.ma5_prev
                    and (m.ma5_curr - m.ma15_curr) >= (m.ma5_prev - m.ma15_prev)
                    and (cls.is_big_body_breakout(m, "LONG") or cls.is_squeeze_breakout(m, "LONG") or (m.close_price - m.open_price >= 0.20 * m.atr))
                )
                ma15_down_slope = m.ma15_prev - m.ma15_curr
                ma15_tolerance = 0.05 * m.atr
                if ma15_down_slope > 0:
                    if not (is_strong_breakout and (ma15_down_slope <= ma15_tolerance or math.isclose(ma15_down_slope, ma15_tolerance, rel_tol=1e-9, abs_tol=0))):
                        return GateDecision(False, "HOLD", "BLOCKED_LONG_BY_MA15_DOWNWARD_SLOPE", details)
            if curr_sl is not None and prev_sl is not None and curr_sl <= prev_sl and not is_true_valley_rail_turn_long:
                return GateDecision(False, "HOLD", "BLOCKED_LONG_MULTI_BAR_STRUCTURE_NOT_HL", details)
            if not is_true_valley_rail_turn_long and m.ma5_curr <= m.ma15_curr and not cls.is_ma_cross_slope_entry(m, "LONG"):
                return GateDecision(False, "HOLD", "BLOCKED_LONG_MA5_NOT_ABOVE_MA15", details)

            # 4.1 長上影避雷針防護 (高波動妖幣放寬至 1.35 實體比，極小實體/十字星維持 0.70 / 0.40)
            upper_wick = m.high_price - max(m.open_price, m.close_price)
            candle_span_long = m.high_price - m.low_price
            body_size_long = abs(m.close_price - m.open_price)
            upper_wick_ratio = upper_wick / (candle_span_long + 1e-8)
            upper_wick_body_ratio = upper_wick / (body_size_long + 1e-8)
            is_tiny_body_long = (math.isfinite(m.atr) and m.atr > 0 and body_size_long < 0.15 * m.atr) or body_size_long == 0
            max_body_ratio_long = 1.35 if (_is_meme and not is_tiny_body_long) else 0.70
            max_span_ratio_long = 0.58 if (_is_meme and not is_tiny_body_long) else 0.40
            if upper_wick_ratio > max_span_ratio_long or upper_wick_body_ratio > max_body_ratio_long:
                return GateDecision(False, "HOLD", "BLOCKED_LONG_LIGHTNING_ROD_UPPER_WICK", details)

            # 4.2 MA5 乖離防追高保護：價格不能離 MA5 太遠 (乖離率 < 1.2% 或 <= 1.2 ATR)
            if m.ma5_curr > 0 and not is_true_valley_rail_turn_long:
                long_bias = (m.close_price - m.ma5_curr) / m.ma5_curr
                if long_bias >= 0.012 and (m.close_price - m.ma5_curr) > 1.2 * m.atr:
                    return GateDecision(False, "HOLD", f"BLOCKED_LONG_MA5_BIAS_OVERHEAT: bias={long_bias:.2%}", {**details, "bias": long_bias})

            # 5. 破軌真偽檢驗與天花板追多防護
            breakout_ok, breakout_reason = cls.verify_breakout_authenticity(
                m,
                "LONG",
                kc_width_ma5=w_ma5,
                kc_width_prev=w_prev,
                kc_lower_prev=l_prev,
                current_swing_low=curr_sl,
                prev_swing_low=prev_sl,
            )
            if not breakout_ok:
                return GateDecision(False, "HOLD", breakout_reason, details)
            is_squeeze_long = cls.is_squeeze_breakout(m, "LONG")
            if not is_squeeze_long and not (cls.is_big_body_breakout(m, "LONG") and m.open_price <= m.kc_middle) and (
                m.close_price > m.kc_upper + 0.8 * m.atr or m.quote > m.kc_upper + 0.8 * m.atr
            ):
                return GateDecision(False, "HOLD", "BLOCKED_LONG_OVERBOUGHT_CEILING_FOMO", details)

            filtered = cls.evaluate_entry_filters(
                m,
                "LONG",
                is_in_cooldown,
                allow_kc_location_override=flat_bottom_pivot_authorized,
                allow_confirmed_pivot_override=flat_bottom_pivot_authorized,
                allow_early_base_breakout=flat_early_base_long_authorized,
            )
            if not filtered.can_execute:
                return filtered

            # 舊開多漏斗（若通過一票否決與空間過濾驗證，則進一步驗證細節觸發點）
            if (
                m.is_closed
                and not is_in_cooldown
                and m.kc_middle > m.kc_middle_prev
                and str(m.macro_trend).upper() != "BEARISH"
                and (curr_sl is None or prev_sl is None or curr_sl > prev_sl)
                and m.close_price > m.open_price
                and m.close_price > m.ma5_curr
                and m.ma5_curr > m.ma5_prev
                and m.ma5_curr > m.ma15_curr
                and m.ma_cross_count_8 < 3
            ):
                return GateDecision(
                    True,
                    "OPEN_LONG",
                    "AUTHORIZED_LONG:TRIGGER_KC_UP_MA5_TURN_LONG",
                    {**details, "trigger": "TRIGGER_KC_UP_MA5_TURN_LONG"},
                )
            trigger_hit = None
            if flat_early_base_long_authorized:
                trigger_hit = "EARLY_BASE_LONG"
            elif cls.is_bottom_pivot_long(m):
                trigger_hit = "TRIGGER_BOTTOM_PIVOT_CROSS"
            elif cls.is_early_breakout_long(m):
                trigger_hit = "TRIGGER_1145_EARLY_BREAKOUT"
            elif cls.is_squeeze_breakout_long(m):
                trigger_hit = "TRIGGER_1148_SQUEEZE_BREAKOUT"
            elif cls.is_expansion(m, "LONG"):
                trigger_hit = "TRIGGER_A_SQUEEZE_EXPANSION"
            elif cls.is_early_long(m):
                trigger_hit = "TRIGGER_EARLY_0748_BREAKOUT"
            elif cls.is_outer_rail_continuation(m, "LONG"):
                trigger_hit = "TRIGGER_OUTER_RAIL_CONTINUATION_LONG"
            elif (
                m.kc_middle <= m.low_price <= m.kc_middle + 0.35 * m.atr
                and m.ma5_prev > m.ma15_prev and m.ma5_curr > m.ma15_curr
            ):
                trigger_hit = "TRIGGER_B_PULLBACK_KC_MIDDLE_BOUNCE"
            elif m.open_price <= m.ma15_curr < m.close_price:
                trigger_hit = "TRIGGER_C_EARLY_MA15_BREAKOUT"
            elif cls.is_slope_aligned_trend_entry(m, "LONG"):
                trigger_hit = "TRIGGER_ALIGNED_TREND_SLOPES"
            if not trigger_hit:
                trigger_hit = cls.priority_channel(m, "LONG")
            if not trigger_hit and flat_early_base_long_authorized:
                trigger_hit = "EARLY_BASE_LONG"

            if not trigger_hit:
                return GateDecision(False, "HOLD", "WAIT_VALID_LONG_TRIGGER", details)

            logger.info(f"🚀 [GATE_LONG_PASS] {m.symbol} 全條件審查通過！授權開多 ({trigger_hit})")
            logger.info("[UI_DISPLAY: 買多] symbol=%s trigger=%s stage=CANDIDATE_NOT_FILL", m.symbol, trigger_hit)
            return GateDecision(True, "OPEN_LONG", f"AUTHORIZED_LONG:{trigger_hit}", {**details, "trigger": trigger_hit})

        return GateDecision(
            False,
            "HOLD",
            "VETO_INVALID_ENTRY_SIDE",
            {"symbol": m.symbol, "side": normalized},
        )

    @classmethod
    def evaluate_pivot_or_cross_open(
        cls,
        m: MarketSnapshot,
        side: Optional[str] = None,
        *,
        position_side: Optional[str] = None,
        has_position: Optional[bool] = None,
        position_size: Optional[float] = None,
        header_exempt: bool = True,
    ) -> GateDecision:
        """
        ⚡ 真峰谷轉彎與 MA5/MA15 交叉最高優先級開倉/反手通道 (Valley Turn / Golden Cross & Peak Turn / Death Cross Override)
        當 1m K 棒確定收線 (is_bar_closed == True) 時：
        1. 谷底轉彎 / 金叉成立 (close_price > ma5_curr 且 ma5_curr > ma5_prev)：
           - 100% 豁免大趨勢標頭 (KC 向上/向下) 與走平限制！
           - 若持空單：當根收線第 1 毫秒發送 CLOSE_SHORT 且同 1 秒瞬間發送 OPEN_LONG！
           - 若為空倉：當根收線瞬間 100% 市價開多 OPEN_LONG！
        2. 頂部轉彎 / 死叉成立 (close_price < ma5_curr 且 ma5_curr < ma5_prev)：
           - 100% 豁免大趨勢標頭與超賣過濾限制！
           - 若持多單：當根收線第 1 毫秒發送 CLOSE_LONG 且同 1 秒瞬間發送 OPEN_SHORT！
           - 若為空倉：當根收線瞬間 100% 市價開空 OPEN_SHORT！
        """
        pos_side = str(position_side if position_side is not None else (m.position_side or "")).upper()
        pos_qty = float(position_size if position_size is not None else (m.position_size or 0.0))
        already_holding = bool((has_position is True) or m.has_position or pos_qty > 0.0 or pos_side in ("LONG", "SHORT"))
        details: Dict[str, Any] = {
            "symbol": m.symbol,
            "quote": m.quote,
            "close_price": m.close_price,
            "ma5_curr": m.ma5_curr,
            "ma5_prev": m.ma5_prev,
            "ma15_curr": m.ma15_curr,
            "position_side": pos_side or None,
        }
        if not m.is_closed:
            return GateDecision(False, "HOLD", "BLOCKED_PIVOT_CROSS_BAR_NOT_CLOSED", details)

        normalized = str(side or "").upper()
        check_long = normalized in ("", "LONG", "OPEN_LONG")
        check_short = normalized in ("", "SHORT", "OPEN_SHORT")

        if check_long and m.close_price > m.ma5_curr and m.ma5_curr > m.ma5_prev:
            is_strict_sym = is_lobster_symbol(m.symbol) or is_pepe_symbol(m.symbol)
            if (not header_exempt or is_strict_sym) and (m.kc_middle <= m.kc_middle_prev or str(m.macro_trend).upper() == "BEARISH"):
                return GateDecision(False, "HOLD", "BLOCKED_LONG_ON_BEARISH_TREND", details)
            if already_holding and pos_side in ("LONG", "OPEN_LONG"):
                return GateDecision(False, "HOLD", "BLOCKED_DUPLICATE_LONG_POSITION_ALREADY_HELD", details)
            is_flip = bool(already_holding and pos_side in ("SHORT", "OPEN_SHORT"))
            trigger = "FLIP_SHORT_TO_LONG_VALLEY_TURN_OR_GOLDEN_CROSS" if is_flip else "TRIGGER_VALLEY_TURN_OR_GOLDEN_CROSS_LONG"
            return GateDecision(
                True,
                "OPEN_LONG",
                f"AUTHORIZED_LONG:{trigger}",
                {
                    **details,
                    "trigger": trigger,
                    "close_action": "CLOSE_SHORT" if is_flip else None,
                    "open_action": "OPEN_LONG",
                    "is_flip": is_flip,
                    "header_exempt": header_exempt,
                },
            )

        if check_short and m.close_price < m.ma5_curr and m.ma5_curr < m.ma5_prev:
            is_strict_sym = is_lobster_symbol(m.symbol) or is_pepe_symbol(m.symbol)
            if (not header_exempt or is_strict_sym) and (m.kc_middle >= m.kc_middle_prev or str(m.macro_trend).upper() == "BULLISH"):
                return GateDecision(False, "HOLD", "BLOCKED_SHORT_ON_BULLISH_TREND", details)
            if already_holding and pos_side in ("SHORT", "OPEN_SHORT"):
                return GateDecision(False, "HOLD", "BLOCKED_DUPLICATE_SHORT_POSITION_ALREADY_HELD", details)
            is_flip = bool(already_holding and pos_side in ("LONG", "OPEN_LONG"))
            trigger = "FLIP_LONG_TO_SHORT_PEAK_TURN_OR_DEATH_CROSS" if is_flip else "TRIGGER_PEAK_TURN_OR_DEATH_CROSS_SHORT"
            return GateDecision(
                True,
                "OPEN_SHORT",
                f"AUTHORIZED_SHORT:{trigger}",
                {
                    **details,
                    "trigger": trigger,
                    "close_action": "CLOSE_LONG" if is_flip else None,
                    "open_action": "OPEN_SHORT",
                    "is_flip": is_flip,
                    "header_exempt": header_exempt,
                    "oversold_exempt": True,
                },
            )

        return GateDecision(False, "HOLD", "WAIT_PIVOT_OR_MA5_TURN_TRIGGER", details)


