"""Staged-lock helpers for the Step 4 net-ROI policy and legacy gross adapter.

Step 4 uses ``evaluate_net_roi_staged_profit_lock`` with per-position initial
margin and net PnL. The separate legacy ``evaluate_staged_profit_lock`` adapter
continues to delegate to the gross account-balance policy.
"""
from dataclasses import dataclass, asdict
import math
import os
from typing import Optional, Tuple, Dict, Any

from core.config import TAKER_FEE_RATE, SLIPPAGE_PCT

# Legacy net-ROE helper parameters only; the active adapter uses gross account ROI.
TIER1_START_ROE_PCT = 10.0
TIER1_RETAIN_RATIO = 0.70
TIER2_START_ROE_PCT = 20.0
TIER2_RETAIN_RATIO = 0.85

EXIT_REASON_TIER1 = "EXIT_BY_STAGED_PROFIT_LOCK_TIER1"
EXIT_REASON_TIER2 = "EXIT_BY_STAGED_PROFIT_LOCK_TIER2"
EXIT_REASON_SCHEME1 = "EXIT_BY_SCHEME1_PROFIT_LOCK_MA3_MA15"
NET_ROI_LOCK_START_PCT = 10.0
NET_ROI_LOCK_GIVEBACK_PCT = 5.0
NET_ROI_LOCK_RULE = "NET_ROE_5_POINT_STAGES_V2"


def check_exit_conditions(
    position: str,
    entry_price: float,
    current_price: float,
    highest_profit_margin: float,
    current_ma3: float,
    current_ma15: float,
    highest_roe_pct: Optional[float] = None,
    current_roe_pct: Optional[float] = None,
    tier1_start_roe_pct: float = 10.0,
    tier1_drawback_pct: float = 0.20,
) -> str:
    """
    # Percentage/ROE trailing exits are retired. The shared gross-USDT
    # watermark in peak_trailing_exit owns the only staged-lock decision.
    return "HOLD"
    方案 1 核心實作：持倉平倉與動態鎖利邏輯判定 (以 10% 門檻 + 20% 回吐鎖利 結合 MA3 / MA15 趨勢濾網)
    支援 SHORT 與 LONG 雙向鏡像。

    核心思想：
    「縱使浮盈從高點回吐達 20%，只要 MA3 依然在 MA15 下方（空單未反轉）/ 上方（多單未反轉），
    就判定這只是影線插針或正常震盪，強制續抱不鎖利；只有當趨勢真正反轉且滿足回吐條件時，才執行平倉。」

    :param position: 當前持倉狀態 ("SHORT", "LONG" 或 "NONE")
    :param entry_price: 開倉價格
    :param current_price: 當前 K 線價格 (或收盤價)
    :param highest_profit_margin: 本筆交易紀錄到的最高浮盈比例 (例如 0.15 代表 15%)
    :param current_ma3: 當前 MA3 數值
    :param current_ma15: 當前 MA15 數值
    :param highest_roe_pct: (可選) 本筆交易最高 ROE%
    :param current_roe_pct: (可選) 當前 ROE%
    :return: 執行的動作 ("HOLD" 續抱, "CLOSE_SHORT" 平空, "CLOSE_LONG" 平多, 或 "NONE")
    """
    pos_side = str(position or "NONE").upper()
    if pos_side not in ("SHORT", "LONG"):
        return "NONE"

    if entry_price <= 0 or current_price <= 0:
        return "HOLD"

    # 1. 計算當前浮盈比例 (空單：(開倉價 - 當前價) / 開倉價；多單：(當前價 - 開倉價) / 開倉價)
    if pos_side == "SHORT":
        current_profit_margin = (entry_price - current_price) / entry_price
    else:
        current_profit_margin = (current_price - entry_price) / entry_price

    # 2. 更新歷史最高浮盈
    if current_profit_margin > highest_profit_margin:
        highest_profit_margin = current_profit_margin

    # 3. 計算從最高點回吐的比例 (Drawdown from Peak)
    if highest_profit_margin > 0:
        profit_drawdown = (highest_profit_margin - current_profit_margin) / highest_profit_margin
    elif highest_roe_pct is not None and current_roe_pct is not None and highest_roe_pct > 0:
        profit_drawdown = max(0.0, (highest_roe_pct - current_roe_pct) / highest_roe_pct)
    else:
        profit_drawdown = 0.0

    # 4. 判定均線趨勢是否發生反轉
    # 空單背景下：MA3 上穿 MA15 (MA3 > MA15) 代表小週期走勢轉強/反彈
    # 多單背景下：MA3 下穿 MA15 (MA3 < MA15) 代表小週期走勢轉弱/回檔
    if pos_side == "SHORT":
        is_trend_reversed = (current_ma3 > current_ma15)
    else:
        is_trend_reversed = (current_ma3 < current_ma15)

    # ----------------------------------------------------
    # 核心方案 1 鎖利與平倉判定邏輯
    # ----------------------------------------------------

    # 條件 A：達到鎖利門檻（價格浮盈 >= tier1_start_roe_pct/100 或 ROE >= tier1_start_roe_pct），且回吐超過 tier1_drawback_pct
    is_reach_threshold = (highest_profit_margin >= (tier1_start_roe_pct / 100.0)) or (highest_roe_pct is not None and highest_roe_pct >= tier1_start_roe_pct)
    is_take_profit_triggered = is_reach_threshold and (profit_drawdown >= tier1_drawback_pct)

    if is_take_profit_triggered:
        # 【加入雙重濾網】：即使回吐達門檻，也要檢查趨勢是否真的反轉
        if is_trend_reversed:
            action = "CLOSE_SHORT" if pos_side == "SHORT" else "CLOSE_LONG"
            return action
        else:
            # 雖然回吐，但 MA3 依然在未反轉側，認定為插針/假拉回，忽略平倉！
            return "HOLD"

    # 條件 B：一般的均線反轉平倉 (即使沒達到 10% 浮盈，只要均線反轉且處於浮盈區亦可離場)
    elif is_trend_reversed and (current_profit_margin > 0 or (current_roe_pct is not None and current_roe_pct > 0)):
        action = "CLOSE_SHORT" if pos_side == "SHORT" else "CLOSE_LONG"
        return action

    return "HOLD"

# 階段 0 強制忽略／否決之震盪與微觀反轉出口候選清單
STAGE0_VETO_EXIT_CANDIDATES = frozenset({
    "EXIT_BY_TREND_BROKEN",
    "EXIT_BY_KC_MID_STRUCTURE_BROKEN",
    "EXIT_SHORT_ON_MA5_FLAT_REVERSAL",
    "EXIT_LONG_ON_MA5_FLAT_REVERSAL",
    "EXIT_BY_KC_MIDLINE_RETRACE",
    "EXIT_BY_MA3_MA15_CROSS",
    "EXIT_PEAK_MA_TURN_PRESSURE",
    "EXIT_BY_PULLBACK",
    "EXIT_ON_MOMENTUM_EXHAUSTION",
})


def calculate_staged_net_pnl_and_roe(
    position: Dict[str, Any],
    price: float,
    side: Optional[str] = None,
) -> Tuple[float, float, float, float]:
    """計算單筆持倉之真實淨損益 (Net PnL)、淨 ROE%、毛利 (Gross PnL) 與總費用 (Total Costs)。

    回傳: (net_pnl, net_roe_pct, gross_pnl, total_costs)
    """
    if not position or price is None:
        return 0.0, 0.0, 0.0, 0.0

    pos_side = str(side or position.get("side", "")).upper()
    if pos_side not in ("LONG", "SHORT"):
        return 0.0, 0.0, 0.0, 0.0

    entry_p = float(position.get("entry_price") or 0.0)
    curr_p = float(price)
    if not (math.isfinite(entry_p) and math.isfinite(curr_p) and entry_p > 0 and curr_p > 0):
        return 0.0, 0.0, 0.0, 0.0

    raw_qty = position.get("qty", position.get("quantity", 0.0))
    qty = abs(float(raw_qty or 0.0))
    if not (math.isfinite(qty) and qty > 0):
        return 0.0, 0.0, 0.0, 0.0

    leverage = float(position.get("leverage") or 5.0)
    if not (math.isfinite(leverage) and leverage > 0):
        leverage = 5.0

    extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
    margin = float(
        position.get("initial_margin")
        or extra.get("initial_margin")
        or position.get("margin")
        or extra.get("margin")
        or 0.0
    )
    if not (math.isfinite(margin) and margin > 0):
        margin = (entry_p * qty) / max(leverage, 1.0)

    # 1. 毛利計算
    if pos_side == "LONG":
        gross_pnl = (curr_p - entry_p) * qty
    else:
        gross_pnl = (entry_p - curr_p) * qty

    # 2. 手續費與滑價扣除
    fee_rate = float(position.get("fee_rate", extra.get("fee_rate", TAKER_FEE_RATE)))
    slippage_pct = float(position.get("slippage_pct", extra.get("slippage_pct", SLIPPAGE_PCT)))
    saved_entry_fee = position.get("entry_fee", extra.get("entry_fee"))
    entry_fee = (
        float(saved_entry_fee)
        if saved_entry_fee is not None
        else entry_p * qty * fee_rate
    )
    exit_fee = curr_p * qty * fee_rate
    slippage_cost = curr_p * qty * slippage_pct
    accumulated_funding = float(
        position.get(
            "accumulated_funding_fee",
            extra.get(
                "accumulated_funding_fee",
                position.get(
                    "funding_fee",
                    extra.get("funding_fee", position.get("realized_funding_fee", 0.0)),
                ),
            ),
        )
    )

    total_costs = entry_fee + exit_fee + slippage_cost + accumulated_funding

    # 3. 淨損益與淨利率
    net_pnl = gross_pnl - total_costs
    net_roe_pct = (net_pnl / margin) * 100.0 if margin > 0 else 0.0

    return net_pnl, net_roe_pct, gross_pnl, total_costs


def update_net_roi_profit_lock_state(
    position: Dict[str, Any],
    current_price: float,
    side: Optional[str] = None,
    *,
    atr_5m: Optional[float] = None,
) -> Optional[Dict[str, float]]:
    """Update a monotonic, initial-margin-normalized net-ROI lock watermark."""
    if not isinstance(position, dict):
        return None

    pos_side = str(side or position.get("side") or "").upper()
    if pos_side not in ("LONG", "SHORT"):
        return None

    try:
        entry = float(position.get("entry_price") or 0.0)
        qty = abs(float(position.get("qty", position.get("quantity", 0.0)) or 0.0))
        leverage = float(position.get("leverage") or 5.0)
        if not all(math.isfinite(value) and value > 0 for value in (entry, qty, leverage)):
            return None

        extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
        initial_margin = float(
            position.get("initial_margin")
            or extra.get("initial_margin")
            or position.get("margin")
            or extra.get("margin")
            or 0.0
        )
        if not math.isfinite(initial_margin) or initial_margin <= 0:
            initial_margin = entry * qty / leverage
        position["initial_margin"] = initial_margin
        extra["initial_margin"] = initial_margin
        if "extra" in position:
            position["extra"] = extra

        net_pnl, current_roi, _, total_costs = calculate_staged_net_pnl_and_roe(
            position, current_price, pos_side,
        )
        state = position.get("net_roi_profit_lock_state") or extra.get("net_roi_profit_lock_state")
        if not isinstance(state, dict):
            state = {}
        position_uid = str(
            position.get("position_uid")
            or extra.get("position_uid")
            or position.get("position_id")
            or position.get("id")
            or (
                f"{position.get('symbol', '')}:{pos_side}:"
                f"{position.get('open_timestamp_ms') or position.get('open_timestamp')}:"
                f"{entry}:{qty}"
            )
        )
        same_position = state.get("position_uid") == position_uid
        same_rule = same_position and state.get("rule") == NET_ROI_LOCK_RULE
        if not same_position:
            state = {}
        peak_roi = max(
            float(position.get("peak_net_roi") or 0.0) if same_position else 0.0,
            float(extra.get("peak_net_roi") or 0.0) if same_position else 0.0,
            float(state.get("peak_net_roi") or 0.0) if same_position else 0.0,
            current_roi,
        )
        # Keep the per-position favorable-price watermark as a migration source.
        # A ruleset version change must not erase a peak already reached by this trade.
        if same_position:
            peak_price_keys = (
                ("peak_price", "highest_price")
                if pos_side == "LONG"
                else ("trough_price", "lowest_price")
            )
            for key in peak_price_keys:
                try:
                    favorable_price = float(position.get(key) or extra.get(key) or 0.0)
                    if math.isfinite(favorable_price) and favorable_price > 0:
                        _, favorable_roe, _, _ = calculate_staged_net_pnl_and_roe(
                            position, favorable_price, pos_side,
                        )
                        if math.isfinite(favorable_roe):
                            peak_roi = max(peak_roi, favorable_roe)
                        break
                except (TypeError, ValueError, OverflowError):
                    continue
        for boundary in (NET_ROI_LOCK_START_PCT,):
            if math.isclose(peak_roi, boundary, rel_tol=0.0, abs_tol=1e-9):
                peak_roi = boundary
                break
        trailing_giveback = NET_ROI_LOCK_GIVEBACK_PCT if peak_roi >= NET_ROI_LOCK_START_PCT else 0.0
        previous_floor = float(state.get("locked_roi_floor") or 0.0) if same_rule else 0.0
        from core.services.exits.net_roe_profit_lock import tiered_net_roe_floor
        calculated_floor, _ = tiered_net_roe_floor(
            peak_roi, trailing_giveback_pct=trailing_giveback,
        )
        candidate_floor = calculated_floor if calculated_floor is not None else 0.0
        locked_floor = max(previous_floor, candidate_floor)
        state.update(
            rule=NET_ROI_LOCK_RULE,
            position_uid=position_uid,
            peak_net_roi=peak_roi,
            locked_roi_floor=locked_floor,
            trailing_giveback_roe_pct=trailing_giveback,
            current_net_roi=current_roi,
            current_net_pnl=net_pnl,
            total_costs=total_costs,
            initial_margin=initial_margin,
        )
        position.update(
            position_uid=position_uid,
            peak_net_roi=peak_roi,
            locked_roi_floor=locked_floor,
            trailing_giveback_roe_pct=trailing_giveback,
            current_net_roi=current_roi,
            current_net_pnl=net_pnl,
            net_roi_profit_lock_state=state,
            net_roi_locked_floor=locked_floor,
        )
        extra.update(
            position_uid=position_uid,
            peak_net_roi=peak_roi,
            locked_roi_floor=locked_floor,
            trailing_giveback_roe_pct=trailing_giveback,
            current_net_roi=current_roi,
            current_net_pnl=net_pnl,
            initial_margin=initial_margin,
            net_roi_profit_lock_state=dict(state),
            net_roi_locked_floor=locked_floor,
        )
        return {
            "peak_net_roi": peak_roi,
            "locked_roi_floor": locked_floor,
            "trailing_giveback_roe_pct": trailing_giveback,
            "current_net_roi": current_roi,
            "current_net_pnl": net_pnl,
            "total_costs": total_costs,
            "initial_margin": initial_margin,
        }
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None


def evaluate_net_roi_staged_profit_lock(
    position: Dict[str, Any],
    current_price: float,
    side: Optional[str] = None,
    *,
    confirmation_price: Optional[float] = None,
    atr_5m: Optional[float] = None,
) -> Tuple[bool, Optional[str], Dict[str, float]]:
    """Evaluate the lock only after a closed higher-timeframe bar confirms it."""
    state = update_net_roi_profit_lock_state(
        position, current_price, side, atr_5m=atr_5m,
    )
    if state is None:
        return False, None, {}
    closed_roe = None
    if confirmation_price is not None:
        _, closed_roe, _, _ = calculate_staged_net_pnl_and_roe(
            position, confirmation_price, side,
        )
    hit = (
        confirmation_price is not None
        and closed_roe is not None
        and state["peak_net_roi"] >= NET_ROI_LOCK_START_PCT
        and state["current_net_roi"] <= state["locked_roi_floor"] + 1e-7
        and closed_roe <= state["locked_roi_floor"] + 1e-7
    )
    state["confirmation_net_roi"] = closed_roe
    return (
        hit,
        "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK" if hit else None,
        state,
    )


def last_closed_5m_lock_reference(frame: Any) -> Optional[Dict[str, float]]:
    """Extract verified completed 5m close/ATR; unknown timeframe fails closed."""
    try:
        import pandas as pd
        from core.services.candle_data import closed_entry_candles

        source = frame
        if isinstance(frame, dict):
            source = frame.get("df_5m")
            if source is None:
                source = frame.get("frame_5m")
            if source is None:
                source = frame.get("raw_df")
        if not isinstance(source, pd.DataFrame):
            return None
        frame_5m = source.attrs.get("df_5m")
        if not isinstance(frame_5m, pd.DataFrame):
            interval = source.attrs.get("timeframe_ms")
            timeframe = str(source.attrs.get("timeframe") or "").lower()
            if interval not in (300_000, 300) and timeframe not in ("5m", "5min", "300s"):
                return None
            frame_5m = source
        closed = closed_entry_candles(frame_5m)
        if closed.empty or "close" not in closed.columns or "atr" not in closed.columns:
            return None
        row = closed.iloc[-1]
        close, atr = float(row["close"]), float(row["atr"])
        if not all(math.isfinite(value) and value > 0 for value in (close, atr)):
            return None
        return {"close": close, "atr": atr}
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return None


def last_closed_5m_close(frame: Any) -> Optional[float]:
    """Extract the verified completed 5m close, if available."""
    reference = last_closed_5m_lock_reference(frame)
    return reference.get("close") if reference else None


def calculate_stage2_revised_floor_roe(peak_roe: float) -> Tuple[int, Optional[float]]:
    """Compatibility adapter for the shared 5-point net-ROE stages."""
    try:
        peak = float(peak_roe)
        if not math.isfinite(peak):
            return 0, None
        from core.services.exits.net_roe_profit_lock import tiered_net_roe_floor
        floor, level = tiered_net_roe_floor(peak)
        return level, floor
    except (TypeError, ValueError, OverflowError):
        return 0, None


def reset_profit_lock(position: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """無條件清除歷史峰值與鎖利記錄，強制重置為 Stage 0。"""
    state = {
        "stage": 0,
        "highest_net_pnl": 0.0,
        "highest_net_roe_pct": 0.0,
        "lock_floor_net_pnl": None,
        "lock_floor_roe_pct": None,
        "highest_favorable_price": None,
        "initial_margin": 0.0,
        "armed": False,
        "is_active": False,
        "display_label": "0.00 USDT (待啟動 | 門檻 +2.40%)",
    }
    if isinstance(position, dict):
        state["initial_margin"] = float(position.get("margin") or 0.0)
        position["staged_profit_lock_state"] = state
        position["highest_net_roe"] = 0.0
        position["peak_net_roe_pct"] = 0.0
        position["profit_lock_armed"] = False
        position["locked_profit_usdt"] = 0.0
        position["breakeven_price"] = None
        position["profit_lock_display_label"] = state["display_label"]
    return state


def get_or_create_staged_state(position: Dict[str, Any]) -> Dict[str, Any]:
    """獲取或初始化持倉物件中之 staged_profit_lock_state 字典。"""
    state = position.get("staged_profit_lock_state")
    if not isinstance(state, dict):
        state = reset_profit_lock(position)
    return state


def update_staged_profit_lock_state(
    position: Dict[str, Any],
    current_price: float,
    side: Optional[str] = None,
) -> Dict[str, Any]:
    """更新持倉之階梯鎖利狀態，嚴格維持單調不減與不可降級性。"""
    state = get_or_create_staged_state(position)
    pos_side = str(side or position.get("side", "")).upper()
    if pos_side not in ("LONG", "SHORT"):
        return state

    from core.services.exits.peak_trailing_exit import update_gross_lock_state
    gross_state = update_gross_lock_state(position, current_price)
    if gross_state is None:
        return state
    step = int(gross_state.get("lock_step") or 0)
    floor = float(gross_state.get("locked_gross_pnl") or 0.0)
    peak_gross = float(gross_state.get("peak_gross_pnl") or 0.0)
    current_gross = float(gross_state.get("current_gross_pnl") or 0.0)
    state.update(stage=step, armed=floor > 0, highest_net_pnl=peak_gross,
                 lock_floor_net_pnl=floor, lock_floor_roe_pct=None,
                 gross_pnl=current_gross,
                 display_label=position.get("profit_lock_display_label", ""))
    position.update(profit_lock_armed=floor > 0)
    return state

    net_pnl, net_roe_pct, _, _ = calculate_staged_net_pnl_and_roe(position, current_price, pos_side)
    entry_p = float(position.get("entry_price") or 0.0)

    # 結合歷史最高價/最低價（若有）推算峰值，確保不會因取樣頻率遺漏高點
    favorable_p = current_price
    if entry_p > 0:
        if pos_side == "LONG":
            saved_fav = float(position.get("highest_price") or state.get("highest_favorable_price") or entry_p)
            favorable_p = max(saved_fav, current_price)
        else:
            saved_fav = float(position.get("lowest_price") or state.get("highest_favorable_price") or entry_p)
            favorable_p = min(saved_fav, current_price)

    fav_net_pnl, fav_net_roe_pct, _, _ = calculate_staged_net_pnl_and_roe(position, favorable_p, pos_side)

    # 歷史最高極值單調遞增
    prev_highest_pnl = float(state.get("highest_net_pnl", 0.0))
    prev_highest_roe = float(state.get("highest_net_roe_pct", 0.0))

    new_highest_pnl = max(prev_highest_pnl, net_pnl, fav_net_pnl)
    new_highest_roe = max(prev_highest_roe, net_roe_pct, fav_net_roe_pct)

    state["highest_net_pnl"] = round(new_highest_pnl, 6)
    state["highest_net_roe_pct"] = round(new_highest_roe, 6)
    state["highest_favorable_price"] = favorable_p

    # 同步回持倉頂層
    position["highest_net_roe"] = state["highest_net_roe_pct"]
    position["peak_net_roe_pct"] = state["highest_net_roe_pct"]

    # 階段單調遞增（不可降級）
    current_stage = int(state.get("stage", 0))

    # 檢查是否啟用最新修訂版階梯鎖利（gross ROI 2.40% 啟動、gross ROI ladder 升級）
    use_revised = bool(
        position.get("use_revised_tiers")
        or os.getenv("USE_REVISED_STAGED_LOCK", "false").lower() in ("true", "1")
    ) and not (
        position.get("profit_lock_tier1_start_usdt") is not None
        and position.get("profit_lock_tier1_floor_usdt") is not None
    )
    if use_revised and not position.get("use_legacy_tiers"):
        rev_stage, rev_floor_roe = calculate_stage2_revised_floor_roe(new_highest_roe)
        if rev_stage > current_stage:
            current_stage = rev_stage
        state["stage"] = current_stage
        state["armed"] = (current_stage >= 1)
        position["profit_lock_armed"] = (current_stage >= 1)

        if rev_floor_roe is not None:
            init_margin = float(state.get("initial_margin") or position.get("margin") or 0.0)
            if init_margin <= 0:
                entry_p = float(position.get("entry_price") or 0.0)
                qty_v = float(position.get("qty") or position.get("quantity") or 0.0)
                lev_v = float(position.get("leverage") or 5.0)
                init_margin = (entry_p * qty_v) / max(lev_v, 1.0) if entry_p > 0 and qty_v > 0 else 100.0
            state["initial_margin"] = init_margin
            floor_pnl = init_margin * (rev_floor_roe / 100.0)
            prev_floor_roe = float(state.get("lock_floor_roe_pct") or 0.0)
            prev_floor_pnl = float(state.get("lock_floor_net_pnl") or 0.0)
            state["lock_floor_roe_pct"] = round(max(prev_floor_roe, rev_floor_roe), 6)
            state["lock_floor_net_pnl"] = round(max(prev_floor_pnl, floor_pnl), 6)
        else:
            state["lock_floor_net_pnl"] = None
            state["lock_floor_roe_pct"] = None
    else:
        # 反轉反手倉可指定第一階段以固定淨損益 U 數觸發與保底；預設仍沿用 ROE 階梯。
        custom_tier1_start = position.get("profit_lock_tier1_start_usdt")
        custom_tier1_floor = position.get("profit_lock_tier1_floor_usdt")
        use_custom_tier1 = custom_tier1_start is not None and custom_tier1_floor is not None
        if use_custom_tier1:
            custom_start = float(custom_tier1_start)
            custom_floor = float(custom_tier1_floor)
        else:
            custom_start = custom_floor = 0.0
        custom_stage1 = use_custom_tier1 and new_highest_pnl >= custom_start

        # 舊版 10% / 20% ROE 階梯（或特定反手倉的固定 U 階段 1）
        if (
            (not use_custom_tier1 or custom_stage1)
            and (
                new_highest_roe >= TIER2_START_ROE_PCT
                or math.isclose(new_highest_roe, TIER2_START_ROE_PCT, rel_tol=1e-9, abs_tol=1e-9)
            )
        ):
            current_stage = 2
        elif (
            custom_stage1
            or (not use_custom_tier1 and (
                new_highest_roe >= TIER1_START_ROE_PCT
                or math.isclose(new_highest_roe, TIER1_START_ROE_PCT, rel_tol=1e-9, abs_tol=1e-9)
            ))
        ):
            if current_stage < 1:
                current_stage = 1

        state["stage"] = current_stage
        state["armed"] = (current_stage >= 1)
        position["profit_lock_armed"] = (current_stage >= 1)

        init_margin = float(state.get("initial_margin") or position.get("margin") or 0.0)
        if init_margin <= 0:
            entry_p = float(position.get("entry_price") or 0.0)
            qty_v = float(position.get("qty") or position.get("quantity") or 0.0)
            lev_v = float(position.get("leverage") or 5.0)
            init_margin = (entry_p * qty_v) / max(lev_v, 1.0) if entry_p > 0 and qty_v > 0 else 100.0
        state["initial_margin"] = init_margin

        if current_stage == 2:
            floor_pnl = new_highest_pnl * TIER2_RETAIN_RATIO
            floor_roe = new_highest_roe * TIER2_RETAIN_RATIO
            if use_custom_tier1:
                floor_pnl = max(floor_pnl, custom_floor, float(state.get("lock_floor_net_pnl") or 0.0))
                floor_roe = max(
                    floor_roe,
                    (floor_pnl / init_margin * 100.0) if init_margin > 0 else 0.0,
                    float(state.get("lock_floor_roe_pct") or 0.0),
                )
            state["lock_floor_net_pnl"] = round(floor_pnl, 6)
            state["lock_floor_roe_pct"] = round(floor_roe, 6)
        elif current_stage == 1:
            floor_pnl = custom_floor if use_custom_tier1 else new_highest_pnl * TIER1_RETAIN_RATIO
            floor_roe = (floor_pnl / init_margin * 100.0) if use_custom_tier1 and init_margin > 0 else new_highest_roe * TIER1_RETAIN_RATIO
            state["lock_floor_net_pnl"] = round(floor_pnl, 6)
            state["lock_floor_roe_pct"] = round(floor_roe, 6)
        else:
            state["lock_floor_net_pnl"] = None
            state["lock_floor_roe_pct"] = None

    # 計算 trigger_price (保本鎖利觸發價)
    floor_pnl = float(state.get("lock_floor_net_pnl") or 0.0)
    floor_roe = float(state.get("lock_floor_roe_pct") or 0.0)
    if current_stage >= 1 and floor_roe > 0 and entry_p > 0:
        lev_v = float(position.get("leverage") or 5.0)
        fee_rate = TAKER_FEE_RATE
        slippage = SLIPPAGE_PCT
        roe_dec = floor_roe / (100.0 * lev_v)
        if pos_side == "LONG":
            denom = 1.0 - fee_rate - slippage
            trig_p = entry_p * (1.0 + fee_rate + roe_dec) / denom if denom > 0 else entry_p
        else:
            denom = 1.0 + fee_rate + slippage
            trig_p = entry_p * (1.0 - fee_rate - roe_dec) / denom if denom > 0 else entry_p
        trig_p = round(trig_p, 8)
        state["trigger_price"] = trig_p
        position["breakeven_price"] = trig_p
        position["stop_price"] = trig_p
        position["locked_profit_usdt"] = round(floor_pnl, 2)

    # 產生即時顯示標籤 (相容於前端 profit_lock_status.display_label)
    if current_stage == 2:
        display_label = f"+{floor_pnl:.2f} USDT（階段 2 動態鎖利｜保底 +{floor_roe:.1f}%｜峰值 +{new_highest_roe:.1f}%）"
    elif current_stage == 1:
        display_label = f"+{floor_pnl:.2f} USDT（階段 1 保底 +{floor_roe:.1f}%｜峰值 +{new_highest_roe:.1f}%）"
    else:
        display_label = "0.00 USDT (待啟動 | 門檻 +2.40%)"

    state["display_label"] = display_label
    state["is_active"] = (current_stage >= 1)
    state["peak_roi_pct"] = round(new_highest_roe, 2)
    state["locked_roi_pct"] = round(floor_roe, 2)
    position["profit_lock_display_label"] = display_label

    return state


def evaluate_staged_profit_lock(
    position: Dict[str, Any],
    current_price: float,
    side: Optional[str] = None,
    current_ma3: Optional[float] = None,
    current_ma15: Optional[float] = None,
) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """Update the shared net-ROE watermark; exits require the 5m close gate."""
    if not position or current_price is None:
        return False, None, {}
    pos_side = str(side or position.get("side", "")).upper()
    if pos_side not in ("LONG", "SHORT"):
        return False, None, {}
    state = update_net_roi_profit_lock_state(position, current_price, pos_side)
    if not isinstance(state, dict):
        return False, None, {}
    net_pnl, net_roe, gross_pnl, total_costs = calculate_staged_net_pnl_and_roe(
        position, current_price, pos_side,
    )
    meta = {
        **state,
        "current_net_pnl": net_pnl,
        "current_net_roe_pct": net_roe,
        "gross_pnl": gross_pnl,
        "total_costs": total_costs,
        "profit_lock_rule": NET_ROI_LOCK_RULE,
    }
    return False, None, meta

    if not position or current_price is None:
        return False, None, {}

    pos_side = str(side or position.get("side", "")).upper()
    if pos_side not in ("LONG", "SHORT"):
        return False, None, {}

    # 1. 更新並取得最新狀態
    state = update_staged_profit_lock_state(position, current_price, pos_side)
    net_pnl, net_roe_pct, gross_pnl, total_costs = calculate_staged_net_pnl_and_roe(position, current_price, pos_side)

    stage = int(state.get("stage", 0))
    floor_pnl = state.get("lock_floor_net_pnl")
    floor_roe = state.get("lock_floor_roe_pct")
    highest_pnl = float(state.get("highest_net_pnl", 0.0))
    highest_roe = float(state.get("highest_net_roe_pct", 0.0))

    meta: Dict[str, Any] = {
        "current_net_pnl": round(net_pnl, 4),
        "current_net_roe_pct": round(net_roe_pct, 4),
        "highest_net_pnl": round(highest_pnl, 4),
        "highest_net_roe_pct": round(highest_roe, 4),
        "stage": stage,
        "armed": bool(state.get("armed", False)),
        "lock_floor_net_pnl": round(floor_pnl, 4) if floor_pnl is not None else None,
        "lock_floor_roe_pct": round(floor_roe, 4) if floor_roe is not None else None,
        "gross_pnl": round(gross_pnl, 4),
        "total_costs": round(total_costs, 4),
        "profit_lock_rule": "STAGED_PROFIT_LOCK_3TIER_WITH_SCHEME1",
        "current_ma3": current_ma3,
        "current_ma15": current_ma15,
    }

    # 階段 0：未啟動鎖利
    if stage == 0 or floor_pnl is None:
        return False, None, meta

    # 觸發判定：浮點數容差比對
    hit_floor = (
        (net_pnl <= floor_pnl or math.isclose(net_pnl, floor_pnl, rel_tol=1e-9, abs_tol=1e-9))
        or (floor_roe is not None and (net_roe_pct <= floor_roe or math.isclose(net_roe_pct, floor_roe, rel_tol=1e-9, abs_tol=1e-9)))
    )

    # ══════════════════════════════════════════════════════════════════
    # 核心修復：階梯鎖利底線（Lock Floor）強制出場優先權
    # 當持倉處於 Stage 1 或 Stage 2 且利潤已觸及/跌破 Lock Floor：
    # 立即觸發鎖利出場，嚴禁被 MA3/MA15 均線排列或一般續抱濾網一票否決！
    # ══════════════════════════════════════════════════════════════════
    if hit_floor:
        if stage == 2:
            reason = EXIT_REASON_TIER2
            meta["cause"] = (
                f"階梯鎖利第二階段強制觸發 ({reason}): "
                f"最高淨利 {highest_pnl:.2f}U ({highest_roe:.2f}%)，"
                f"現利縮水至 {net_pnl:.2f}U ({net_roe_pct:.2f}%) 觸及/跌破鎖利底線 {floor_pnl:.2f}U ({floor_roe:.2f}%)，"
                f"鎖利底線享有最高強制出場優先權（嚴禁被均線濾網一票否決），落袋保利！"
            )
            return True, reason, meta
        elif stage == 1:
            reason = EXIT_REASON_TIER1
            meta["cause"] = (
                f"階梯鎖利第一階段強制觸發 ({reason}): "
                f"最高淨利 {highest_pnl:.2f}U ({highest_roe:.2f}%)，"
                f"現利縮水至 {net_pnl:.2f}U ({net_roe_pct:.2f}%) 觸及/跌破鎖利底線 {floor_pnl:.2f}U ({floor_roe:.2f}%)，"
                f"鎖利底線享有最高強制出場優先權（嚴禁被均線濾網一票否決），落袋保利！"
            )
            return True, reason, meta

    # 🎯 方案 1 觸發判定（僅用於尚未觸及 Lock Floor 時之一般趨勢輔助鎖利）：
    # 最高淨利 >= 5.0%，且自最高點回吐 >= 20%
    scheme1_triggered = False
    entry_p = float(position.get("entry_price") or 0.0)
    if highest_pnl > 0 and (highest_roe >= 5.0 or (entry_p > 0 and (highest_pnl / entry_p) >= 0.05)):
        profit_drawdown = (highest_pnl - net_pnl) / highest_pnl
        if profit_drawdown >= 0.20 or math.isclose(profit_drawdown, 0.20, rel_tol=1e-9, abs_tol=1e-9):
            scheme1_triggered = True

    if scheme1_triggered:
        # 🎯 方案 1 核心過濾：尚未跌破 Lock Floor，但回吐達 20% 時，若 MA3 仍未反轉，判定為插針/假拉回，續抱！
        # 但若利潤已經大幅回吐接近成本線 (net_roe_pct <= 1.5% 且最高浮盈 >= 5%)，絕不否決，強制平倉保本保手續費！
        is_near_breakeven = (highest_roe >= 5.0 and net_roe_pct <= 1.5)
        if not is_near_breakeven and current_ma3 is not None and current_ma15 is not None:
            if pos_side == "SHORT" and current_ma3 <= current_ma15:
                meta["cause"] = (
                    f"[忽略鎖利] 最高淨利 {highest_pnl:.2f}U ({highest_roe:.2f}%)，現利縮水至 {net_pnl:.2f}U，"
                    f"尚未跌破階梯鎖利底線，且 MA3 ({current_ma3:.6f}) 仍低於 MA15 ({current_ma15:.6f})，趨勢未反轉，"
                    f"判定為插針洗盤雜訊，一票否決平倉，繼續讓利潤奔跑！"
                )
                return False, "VETO_HOLD_SCHEME1_MA3_MA15_FILTER", meta
            elif pos_side == "LONG" and current_ma3 >= current_ma15:
                meta["cause"] = (
                    f"[忽略鎖利] 最高淨利 {highest_pnl:.2f}U ({highest_roe:.2f}%)，現利縮水至 {net_pnl:.2f}U，"
                    f"尚未跌破階梯鎖利底線，且 MA3 ({current_ma3:.6f}) 仍高於 MA15 ({current_ma15:.6f})，趨勢未反轉，"
                    f"判定為插針洗盤雜訊，一票否決平倉，繼續讓利潤奔跑！"
                )
                return False, "VETO_HOLD_SCHEME1_MA3_MA15_FILTER", meta

        reason = EXIT_REASON_SCHEME1
        meta["cause"] = (
            f"方案1鎖利觸發 ({reason}): 最高浮盈 {highest_pnl:.2f}U ({highest_roe:.2f}%)，"
            f"回吐達 {(highest_pnl-net_pnl)/highest_pnl*100:.1f}% >= 20%，且 MA3/MA15 趨勢已反轉，落袋保利！"
        )
        return True, reason, meta

    return False, None, meta


def check_stage0_veto_hold(
    position: Dict[str, Any],
    candidate_reason: str,
    current_price: Optional[float] = None,
    side: Optional[str] = None,
) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """在階段 0（歷史最高淨利率 < 10%）執行強制鎖倉防洗（VETO_HOLD）。

    一律忽略 MA3 交叉、中軌回踩及短線震盪反轉訊號。
    絕對安全出口（3 ATR 硬止損、瀑布、反側破軌）不受影響。
    """
    if not candidate_reason:
        return False, None, {}

    # 若持倉處於階段 0
    state = get_or_create_staged_state(position)
    if current_price is not None:
        state = update_staged_profit_lock_state(position, current_price, side)

    stage = int(state.get("stage", 0))
    highest_roe = float(state.get("highest_net_roe_pct", 0.0))

    if stage == 0 and highest_roe < TIER1_START_ROE_PCT:
        reason_upper = str(candidate_reason).upper()
        # Stage 0 時所有一般策略出口都要等真峰谷授權；緊急出口由上層安全 Gate 優先處理。
        should_veto = (
            candidate_reason in STAGE0_VETO_EXIT_CANDIDATES
            or "MA3" in reason_upper
            or "MIDLINE" in reason_upper
            or "RETRACE" in reason_upper
            or "PULLBACK" in reason_upper
            or "MOMENTUM_EXHAUSTION" in reason_upper
        )
        if should_veto:
            veto_meta = {
                "stage": 0,
                "highest_net_roe_pct": highest_roe,
                "suppressed_exit_reason": candidate_reason,
                "cause": (
                    f"階段0防震盪鎖倉鐵律一票否決 (VETO_HOLD): "
                    f"歷史最高淨利率未達{TIER1_START_ROE_PCT:.1f}% (peak={highest_roe:.2f}% < {TIER1_START_ROE_PCT:.1f}%)，"
                    f"忽略微觀反轉雜訊 ({candidate_reason})，強制續抱！"
                ),
            }
            return True, "VETO_HOLD", veto_meta

    return False, None, {}
