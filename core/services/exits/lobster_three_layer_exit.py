"""Sole 2-exit system for 龙虾/USDT (NO percentage hard stop, NO 5M EMA5 hold veto, 100% symmetric LONG/SHORT):
Exit A (highest direct priority): 7-tier progressive anti-washout margin Net ROI trailing TP (shared `current_lock_floor_roi`).
Exit B (before +3.0% activation): Closed-bar 1M KC midline cross exit (0.08% buffer) + Tick-level opposite 1M outer band collapse.
"""

from __future__ import annotations

import json
import math
import os
from typing import Any, Dict, Optional, Tuple

# 唯一一套 7 階漸進收緊抗洗盤移動停利
SEVEN_TIER_FIXED_BANDS: Tuple[Tuple[int, float, float, float], ...] = (
    (1, 3.0, 5.0, 1.0),
    (2, 5.0, 7.0, 2.0),
    (3, 7.0, 8.0, 4.0),
    (4, 8.0, 10.0, 5.0),
)
MIDLINE_BREAK_BUFFER_PCT = 0.0008  # 0.08% 過濾 1 tick 摩擦毛刺

# ── 持倉 3M EMA3 收斂單向防守與防洗盤開關參數（只做提前止損或單向收緊停利，絕不放寬）──
ENABLE_3M_EMA3_CONVERGENCE_DEFENSE = False  # 關閉成本區間收斂洗盤，改由真峰谷三點樞紐獲利了結 ＋ 3M 結構破壞認錯
ENABLE_TRUE_PEAK_VALLEY_PIVOT_EXIT = True   # 啟用真峰谷三點樞紐平倉（須同時破 MA5 與前低/前高確認，防中繼換手誤平）
TRUE_PIVOT_MIN_PEAK_ROE = 3.5               # 須波段最高淨浮盈 >= +3.5% 才啟動真峰谷整筆平倉（< 3.5% 交由分批止盈/續抱）


def _evaluate_true_peak_valley_pivot_exit(
    side_u: str,
    closed_1m: Any,
    peak_net_roi_pct: float,
    extra: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """真峰谷三點樞紐及時平倉（須同時跌破 1M MA5 與中間棒低點/突破 MA5 與中間棒高點，防中繼換手誤平，多空 100% 對稱）。"""
    if not ENABLE_TRUE_PEAK_VALLEY_PIVOT_EXIT or peak_net_roi_pct < TRUE_PIVOT_MIN_PEAK_ROE:
        return None
    if closed_1m is None or len(closed_1m) < 3:
        return None
    try:
        o2, h2, l2, c2 = float(closed_1m["open"].iloc[-3]), float(closed_1m["high"].iloc[-3]), float(closed_1m["low"].iloc[-3]), float(closed_1m["close"].iloc[-3])
        o1, h1, l1, c1 = float(closed_1m["open"].iloc[-2]), float(closed_1m["high"].iloc[-2]), float(closed_1m["low"].iloc[-2]), float(closed_1m["close"].iloc[-2])
        o0, h0, l0, c0 = float(closed_1m["open"].iloc[-1]), float(closed_1m["high"].iloc[-1]), float(closed_1m["low"].iloc[-1]), float(closed_1m["close"].iloc[-1])
        if "MA5" in closed_1m.columns:
            ma5_1m = float(closed_1m["MA5"].iloc[-1])
        elif "ma5" in closed_1m.columns:
            ma5_1m = float(closed_1m["ma5"].iloc[-1])
        else:
            ma5_1m = float(closed_1m["close"].astype(float).rolling(5, min_periods=1).mean().iloc[-1])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (o2, h2, l2, c2, o1, h1, l1, c1, o0, h0, l0, c0, ma5_1m)):
        return None

    mid_body_1 = (o1 + c1) / 2.0
    if side_u == "LONG":
        # 多單真峰頂：中間棒 High 鶴立雞群，且確認棒收陰跌破實體中點與 1M MA5
        if h1 > h2 and h1 > h0 and c0 < o0 and c0 < mid_body_1 and c0 < ma5_1m:
            extra["exit_in_flight"] = True
            return {
                "reason": "EXIT_TRUE_PEAK_PIVOT_LONG",
                "zh_label": f"真峰頂結構確認平多(峰值+{peak_net_roi_pct:.2f}%)",
                "exit_category": "TRUE_PIVOT_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "reduceOnly": True,
                "order_type": "MARKET",
                "peak_net_roi_pct": peak_net_roi_pct,
            }
    else:
        # 空單真谷底：中間棒 Low 探底，且確認棒收陽突破實體中點與 1M MA5
        if l1 < l2 and l1 < l0 and c0 > o0 and c0 > mid_body_1 and c0 > ma5_1m:
            extra["exit_in_flight"] = True
            return {
                "reason": "EXIT_TRUE_VALLEY_PIVOT_SHORT",
                "zh_label": f"真谷底結構確認平空(峰值+{peak_net_roi_pct:.2f}%)",
                "exit_category": "TRUE_PIVOT_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "reduceOnly": True,
                "order_type": "MARKET",
                "peak_net_roi_pct": peak_net_roi_pct,
            }
    return None
MIN_PROFIT_ROE_FOR_TIGHTEN = 3.0            # 起手預設：浮盈 >= 3.0% 改為單向收緊鎖利，< 3.0% 提前平倉防守
CONVERGENCE_EXIT_DIST_RATIO = 0.15          # 收斂縮回 3M KC 通道半寬 <= 15%（或反穿中軌）時觸發提前防守
EXIT_REQUIRE_CANDLE_CLOSE = True            # 技術性均線離場一律以「已收盤 K 線」確認，防盤中假反抽/假回測插針洗出場
EXIT_EMA_BREAK_BUFFER_PCT = 0.0008          # 收盤站穩/跌破 5M EMA10 或 3M KC 中軌之緩衝比例（預設 0.08%）
TRAIL_BY_3M_EMA3_ON_EXPANSION = True        # 順勢乖離擴大時不主動全平，改將移動停利線單向追蹤 3M EMA3 緩衝區
TRAIL_3M_EMA3_BUFFER_PCT = 0.0010           # 順勢擴張時追蹤 3M EMA3 外側之緩衝比例（預設 0.10%）

# ── 持倉結構破壞平倉與防秒平開關（移除 1M 短線出口與固定百分比硬止損）──
ENABLE_1M_WATERFALL_EXIT = False             # 移除 1M 級別即時大瀑布／短線平倉出口
ENABLE_FIXED_HARD_SL_8PCT = True             # 保底硬止損（-8.0% ROE，最高優先權、絕不被任何濾網阻擋）
ENABLE_V3_PARTIAL_TP_AND_STAGNATION = True   # V3 分批止盈(50%外軌鎖利+保本移動) ＋ 18 根 1M 停滯出場
V3_PARTIAL_TP_MIN_ROE = 2.5                  # 第一批 50% 止盈門檻（觸及 1M KC 外軌且淨 ROE >= +2.5%）
V3_PARTIAL_TP_BREAKEVEN_FLOOR = 0.8          # 50% 止盈後剩餘倉位鎖利底線立即移至 +0.8% 保本
V3_MIN_REMAINING_NOTIONAL_USDT = 5.0         # 分批平倉精度防呆：剩餘名義價值 < 5 USDT 則直接全平
V3_STAGNATION_BARS = 18                      # 停滯出場：持倉滿 18 根 1M K 線仍無動能推進 (|ROE| < 1.0%) 提前離場
MIN_HOLD_3M_BARS_BEFORE_STRUCT_EXIT = 2      # 剛開倉緩衝保護：至少等待 2 根 3M 收盤確認（除非結構已明顯反轉）

# ── 3M 級別大瀑布／急跌即時應對開關與參數（不改寫既有鎖利表，且防 1M 雜訊誤觸）──
ENABLE_WATERFALL_FLASH_HANDLER = True        # 總開關：啟用多空雙向 3M 級別大瀑布／急跌即時應對
WATERFALL_3M_ATR_MULT = 2.2                  # 急跌認定：3M 單段跌幅 >= 2.2 * 3M_ATR
WATERFALL_MIN_DROP_PCT = 0.018               # 或單段急跌幅度 >= 1.8%
SHORT_WATERFALL_EARLY_LOCK_MIN_ROE = 2.5     # 空單急跌提前加速啟動鎖利門檻（淨 ROE >= +2.5%）
SHORT_WATERFALL_LOCK_RETAIN_RATIO = 0.65     # 空單急跌拉緊鎖利比例（保留 65% 峰值獲利，只升不降）


def _evaluate_waterfall_flash_crash_exit(
    side_u: str,
    current_price: float,
    frame_3m: Any,
    frame_5m: Any,
    net_roi_pct: Optional[float],
    extra: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """3M 級別大瀑布／急跌即時應對（空單加速保利／反彈保護；多單破位加速認錯）。"""
    if not ENABLE_WATERFALL_FLASH_HANDLER or not (math.isfinite(current_price) and current_price > 0):
        return None
    closed_3m = _closed_rows(frame_3m)
    if closed_3m is None or len(closed_3m) < 2:
        return None
    try:
        o3 = float(closed_3m["open"].iloc[-1]) if "open" in closed_3m.columns else float(closed_3m["close"].iloc[-1])
        m3_c = float(closed_3m["kc_middle"].iloc[-1]) if "kc_middle" in closed_3m.columns else 0.0
        m3_p = float(closed_3m["kc_middle"].iloc[-2]) if "kc_middle" in closed_3m.columns else 0.0
        atr_3m = float(closed_3m["atr"].iloc[-1]) if "atr" in closed_3m.columns else 0.0
        e7_3_s = (
            closed_3m["ema7"].astype(float)
            if "ema7" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=7, adjust=False).mean()
        )
        e7_3_c = float(e7_3_s.iloc[-1])
    except (KeyError, TypeError, ValueError, IndexError):
        return None

    if not all(math.isfinite(v) and v > 0 for v in (o3, e7_3_c)):
        return None

    e7_5_c = e10_5_c = 0.0
    closed_5m = _closed_rows(frame_5m)
    if closed_5m is not None and len(closed_5m) >= 1:
        try:
            e7_5_s = (
                closed_5m["ema7"].astype(float)
                if "ema7" in closed_5m.columns
                else closed_5m["close"].astype(float).ewm(span=7, adjust=False).mean()
            )
            e10_5_s = (
                closed_5m["ema10"].astype(float)
                if "ema10" in closed_5m.columns
                else closed_5m["close"].astype(float).ewm(span=10, adjust=False).mean()
            )
            e7_5_c = float(e7_5_s.iloc[-1])
            e10_5_c = float(e10_5_s.iloc[-1])
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    drop_3m = max(0.0, o3 - current_price)
    drop_pct = (drop_3m / o3) if o3 > 0 else 0.0
    is_waterfall_drop = (
        (math.isfinite(atr_3m) and atr_3m > 0 and drop_3m >= WATERFALL_3M_ATR_MULT * atr_3m)
        or (drop_pct >= WATERFALL_MIN_DROP_PCT)
    )

    if side_u == "SHORT":
        # 1. 空單急跌加速啟動鎖利並單向拉緊保護線
        if is_waterfall_drop and net_roi_pct is not None and math.isfinite(net_roi_pct) and net_roi_pct >= SHORT_WATERFALL_EARLY_LOCK_MIN_ROE:
            extra["short_waterfall_lock_active"] = True
            tight_floor = round(net_roi_pct * SHORT_WATERFALL_LOCK_RETAIN_RATIO, 2)
            prev_hi = float(extra.get("highest_lock_floor_roe") or 0.0)
            if tight_floor > prev_hi:
                extra["highest_lock_floor_roe"] = tight_floor
                extra["current_lock_floor_roi"] = max(float(extra.get("current_lock_floor_roi") or 0.0), tight_floor)

        # 2. 空單急跌後快速反彈站回 3M/5M EMA7 或觸及拉緊鎖利線 -> 立刻平空鎖利
        if extra.get("short_waterfall_lock_active"):
            bounced_above_ema = (current_price > e7_3_c) and (e7_5_c <= 0 or current_price > e7_5_c)
            if bounced_above_ema:
                extra["exit_in_flight"] = True
                return {
                    "reason": "SHORT_WATERFALL_PROFIT_LOCK",
                    "zh_label": "空單急跌反彈站回均線鎖利平空",
                    "exit_category": "PROFIT_LOCK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "reduceOnly": True,
                    "order_type": "MARKET",
                    "net_roi_pct": net_roi_pct,
                }
            hi_floor = float(extra.get("highest_lock_floor_roe") or 0.0)
            if hi_floor > 0 and net_roi_pct is not None and math.isfinite(net_roi_pct) and net_roi_pct <= hi_floor:
                extra["exit_in_flight"] = True
                return {
                    "reason": "SHORT_TRAIL_LOCK_EXIT",
                    "zh_label": f"空單急跌移動鎖利(保+{hi_floor:.2f}%)平空",
                    "exit_category": "PROFIT_LOCK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "reduceOnly": True,
                    "order_type": "MARKET",
                    "net_roi_pct": net_roi_pct,
                }
    else:
        # 多單遇急跌大瀑布：跌破 3M KC 中軌與 3M/5M 均線群，且（3M 中軌轉下 或 達大瀑布門檻）-> 立刻認錯平多
        below_cluster = (
            (m3_c > 0 and current_price < m3_c)
            and (current_price < e7_3_c)
            and (e10_5_c <= 0 or current_price < e10_5_c)
        )
        m3_turned_down = (m3_c > 0 and m3_p > 0 and m3_c < m3_p)
        if is_waterfall_drop and below_cluster and (m3_turned_down or drop_pct >= WATERFALL_MIN_DROP_PCT):
            extra["exit_in_flight"] = True
            return {
                "reason": "LONG_WATERFALL_BREAKDOWN_EXIT",
                "zh_label": "多單急跌破位加速認錯平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "reduceOnly": True,
                "order_type": "MARKET",
                "net_roi_pct": net_roi_pct,
            }

    return None

# ── 作法 B（改方向平倉 + 保護性防線）開關與參數 ──
ENABLE_PLAN_B_EMA10_DIRECTION_EXIT = False  # 關閉簡化保本，全面啟用平滑遞進鎖利表（Monotonic Ratchet）＋ A 方案 3M 結構 OR 並行
PLAN_B_BREAKEVEN_TRIGGER_ROE = 6.0          # 浮盈拉開達 +6.0% ROE 後啟動移動保本防線
PLAN_B_BREAKEVEN_FLOOR_ROE = 1.0            # 保本底線 +1.0% ROE（覆蓋雙邊手續費，避免獲利單變虧損單）


def update_expansion_3m_ema3_trail(
    side_u: str,
    e3_c: float,
    extra: Dict[str, Any],
    *,
    buffer_pct: float = TRAIL_3M_EMA3_BUFFER_PCT,
) -> float:
    """順勢乖離擴大時單向推進 3M EMA3 貼身移動停利線（多單只升不降、空單只降不升）。"""
    if not (TRAIL_BY_3M_EMA3_ON_EXPANSION and math.isfinite(e3_c) and e3_c > 0):
        return float(extra.get("ema3_trail_stop_price") or 0.0)
    prev_trail = float(extra.get("ema3_trail_stop_price") or 0.0)
    if side_u == "LONG":
        cand = round(e3_c * (1.0 - float(buffer_pct)), 8)
        new_trail = max(prev_trail, cand) if prev_trail > 0 else cand
    else:
        cand = round(e3_c * (1.0 + float(buffer_pct)), 8)
        new_trail = min(prev_trail, cand) if prev_trail > 0 else cand
    extra["ema3_trail_stop_price"] = new_trail
    return new_trail


def _evaluate_3m_ema3_convergence_defense(
    side_u: str,
    frame_3m: Any,
    net_roi_pct: Optional[float],
    tier: int,
    extra: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """單向防守：3M EMA3 向 3M KC 中軌收斂時，低浮盈提前平倉、高浮盈單向收緊鎖利線。"""
    if not ENABLE_3M_EMA3_CONVERGENCE_DEFENSE or net_roi_pct is None or not math.isfinite(net_roi_pct):
        return None
    closed_3m = _closed_rows(frame_3m)
    if closed_3m is None or len(closed_3m) < 2:
        return None
    if "kc_middle" not in closed_3m.columns or "kc_upper" not in closed_3m.columns:
        return None
    try:
        mid_c = float(closed_3m["kc_middle"].iloc[-1])
        mid_p = float(closed_3m["kc_middle"].iloc[-2])
        half_w = float(closed_3m["kc_upper"].iloc[-1]) - mid_c
        e3_s = (
            closed_3m["ema3"].astype(float)
            if "ema3" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
        )
        e3_c, e3_p = float(e3_s.iloc[-1]), float(e3_s.iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (mid_c, mid_p, half_w, e3_c, e3_p)):
        return None

    dist_now = abs(e3_c - mid_c)
    dist_prev = abs(e3_p - mid_p)
    if dist_now >= dist_prev:
        return None  # 仍在擴張，不介入

    crossed_opposite = (e3_c <= mid_c) if side_u == "LONG" else (e3_c >= mid_c)
    if net_roi_pct < MIN_PROFIT_ROE_FOR_TIGHTEN and tier == 0:
        if dist_now <= CONVERGENCE_EXIT_DIST_RATIO * half_w or crossed_opposite:
            extra["exit_in_flight"] = True
            side_zh = "平多" if side_u == "LONG" else "平空"
            return {
                "reason": f"EXIT_3M_EMA3_CONVERGENCE_DEFENSE_{side_u}",
                "zh_label": f"3M EMA3收斂提前防守{side_zh}",
                "exit_category": "CONVERGENCE_DEFENSE_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "reduceOnly": True,
                "order_type": "MARKET",
                "net_roi_pct": net_roi_pct,
            }
    else:
        # 已達明顯浮盈（>= 3.0% 或已啟動鎖利）：單向往獲利方向收緊鎖利線，絕不調鬆
        tighten_floor = round(net_roi_pct * 0.70, 2)
        prev_hi = float(extra.get("highest_lock_floor_roe") or 0.0)
        if tighten_floor > prev_hi:
            extra["highest_lock_floor_roe"] = tighten_floor
            extra["current_lock_floor_roi"] = max(float(extra.get("current_lock_floor_roi") or 0.0), tighten_floor)
            extra["convergence_tightened"] = True
    return None


def reset_exit_dynamic_state(extra: Optional[Dict[str, Any]], state_machine: Any = None) -> None:
    """Clean-reset all dynamic lock state immediately upon position close (position_amt == 0)."""
    if isinstance(extra, dict):
        for key in (
            "peak_net_roi_pct", "current_net_roi_pct", "current_lock_floor_roi",
            "lock_tier", "lock_floor_pct",
            "consolidation_bars_held", "last_consolidation_bar_ts",
            "htf_line_break_streak", "last_htf_break_bar_ts",
            "dynamic_lock_floor_price", "net_roi_profit_lock_state",
            "htf_hold_status", "_peak_roi_pos_key", "high_water_price",
            "max_ema3_kc_spread", "exit_in_flight",
            "stage_b_locked", "highest_lock_floor_roe",
        ):
            extra.pop(key, None)
    if state_machine is not None:
        for attr in ("consolidation_bars_held", "htf_line_break_streak"):
            if hasattr(state_machine, attr):
                setattr(state_machine, attr, 0)


def is_timestamp_cooldown_active(cooldown_until_ts: float, now_ts: Optional[float] = None) -> bool:
    import time as _time
    now_val = float(now_ts if now_ts is not None else _time.time())
    return float(cooldown_until_ts or 0.0) > now_val


def compute_htf_cooldown_until_ts(exit_ts: Optional[float] = None, cooldown_sec: float = 120.0) -> float:
    import time as _time
    base = float(exit_ts if exit_ts is not None else _time.time())
    return base + float(cooldown_sec)


def _state_machine_path(symbol: str, path: Optional[str] = None) -> str:
    if path:
        return path
    safe_sym = str(symbol or "龙虾_USDT").replace("/", "_").replace(":", "_")
    return os.path.join("data", f"state_machine_{safe_sym}.json")


def save_exit_state_machine(symbol: str, state: Dict[str, Any], path: Optional[str] = None) -> str:
    """持久化儲存 peak_roe、stage_b_locked、highest_lock_floor_roe 與 exit_in_flight。"""
    target = _state_machine_path(symbol, path)
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    payload = {
        "peak_roe": round(float(state.get("peak_roe", state.get("peak_net_roi_pct", 0.0)) or 0.0), 4),
        "stage_b_locked": bool(state.get("stage_b_locked", False)),
        "highest_lock_floor_roe": round(float(state.get("highest_lock_floor_roe", 0.0) or 0.0), 4),
        "exit_in_flight": bool(state.get("exit_in_flight", False)),
    }
    tmp_path = f"{target}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, target)
    return target


def load_exit_state_machine(symbol: str, path: Optional[str] = None) -> Dict[str, Any]:
    """載入持久化狀態機（重啟不遺失 peak_roe / stage_b_locked / highest_lock_floor_roe）。"""
    target = _state_machine_path(symbol, path)
    default_state = {
        "peak_roe": 0.0,
        "stage_b_locked": False,
        "highest_lock_floor_roe": 0.0,
        "exit_in_flight": False,
    }
    if not os.path.exists(target):
        return default_state
    try:
        with open(target, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return default_state
        return {
            "peak_roe": round(float(raw.get("peak_roe", 0.0) or 0.0), 4),
            "stage_b_locked": bool(raw.get("stage_b_locked", False)),
            "highest_lock_floor_roe": round(float(raw.get("highest_lock_floor_roe", 0.0) or 0.0), 4),
            "exit_in_flight": bool(raw.get("exit_in_flight", False)),
        }
    except Exception:
        return default_state


def reconcile_exit_state_with_exchange_position(
    symbol: str,
    position_amt: float,
    mark_price: float,
    state: Optional[Dict[str, Any]] = None,
    path: Optional[str] = None,
) -> Dict[str, Any]:
    """交易所真實倉位對帳防呆：實際持倉為 0 或名義價值 < 1.0 USDT 碎倉時，自動清空殘留狀態。"""
    notional = abs(float(position_amt or 0.0)) * abs(float(mark_price or 0.0))
    if abs(float(position_amt or 0.0)) <= 0.0 or notional < 1.0:
        clean = {
            "peak_roe": 0.0,
            "stage_b_locked": False,
            "highest_lock_floor_roe": 0.0,
            "exit_in_flight": False,
        }
        if isinstance(state, dict):
            reset_exit_dynamic_state(state)
            state.update(clean)
        save_exit_state_machine(symbol, clean, path=path)
        return clean
    cur = dict(state) if isinstance(state, dict) else load_exit_state_machine(symbol, path=path)
    return cur


def compute_step_lock_tier_and_floor(peak_net_roi_pct: float, atr_roe: float = 0.0) -> Tuple[int, float, float]:
    """Return (tier, milestone_pct, raw_lock_roe) for 5x leverage monotonic ROE ladder + high-peak ATR trail:
    <4%: none | 4~5.99%: +1.2% | 6~6.99%: +2.0% | 7~7.99%: +3.0% | 8~8.99%: +4.0% | 9~9.99%: +5.0% | 10~13.99%: +6.0% | 14~18.99%: +10.0% | >=19%: MFE - max(3.0%, 1.2 * atr_roe).
    """
    if not math.isfinite(peak_net_roi_pct) or peak_net_roi_pct < 4.0:
        return 0, 0.0, 0.0
    if peak_net_roi_pct < 6.0:
        return 1, 4.0, 1.2
    if peak_net_roi_pct < 7.0:
        return 2, 6.0, 2.0
    if peak_net_roi_pct < 8.0:
        return 3, 7.0, 3.0
    if peak_net_roi_pct < 9.0:
        return 4, 8.0, 4.0
    if peak_net_roi_pct < 10.0:
        return 5, 9.0, 5.0
    if peak_net_roi_pct < 14.0:
        return 6, 10.0, 6.0
    if peak_net_roi_pct < 19.0:
        return 7, 14.0, 10.0
    safe_atr_roe = atr_roe if (math.isfinite(atr_roe) and atr_roe > 0.0) else 0.0
    trail_dist = max(3.0, 1.2 * safe_atr_roe)
    return 8, 19.0, round(max(10.0, peak_net_roi_pct - trail_dist), 2)


def _compute_lock_floor_price(
    side_u: str,
    entry_price: float,
    leverage: float,
    floor_roi_pct: float,
    fee_rate: float = 0.0005,
) -> float:
    if entry_price <= 0 or leverage <= 0 or floor_roi_pct <= 0:
        return 0.0
    # Approximate price corresponding to net_roi_pct == floor_roi_pct
    delta_pct = (floor_roi_pct / 100.0) / leverage + 2.0 * fee_rate
    if side_u == "LONG":
        return round(entry_price * (1.0 + delta_pct), 8)
    return round(entry_price * (1.0 - delta_pct), 8)


def _extract_entry_ts_ms(position: Any) -> int:
    if isinstance(position, dict):
        data = position
    elif callable(getattr(position, "to_dict", None)):
        data = position.to_dict()
    else:
        data = vars(position)
    for key in (
        "entry_kline_open_time",
        "open_timestamp_ms",
        "open_timestamp",
        "entry_timestamp",
    ):
        try:
            val = float(data.get(key) or 0.0)
        except (TypeError, ValueError, OverflowError):
            val = 0.0
        if math.isfinite(val) and val > 0:
            return int(val * 1000.0) if val < 1e11 else int(val)
    return 0


def _closed_rows(frame: Any):
    if frame is None or len(frame) == 0:
        return None
    if hasattr(frame, "columns") and "is_closed" in frame.columns:
        closed = frame[frame["is_closed"] != False]  # noqa: E712
        return closed if len(closed) > 0 else None
    return frame


def compute_position_net_roi_pct(
    position: Any,
    current_price: float,
    *,
    fee_rate: float = 0.0005,
) -> Optional[float]:
    """Precision margin Net ROI % using initial_margin = (entry_price * qty) / leverage."""
    side_u = str(
        position.get("side") if isinstance(position, dict) else getattr(position.side, "value", position.side)
    ).upper()
    if side_u not in {"LONG", "SHORT"} or not (math.isfinite(current_price) and current_price > 0):
        return None
    data = (
        position if isinstance(position, dict)
        else position.to_dict() if callable(getattr(position, "to_dict", None))
        else vars(position)
    )
    entry_price = float(data.get("entry_price") or 0.0)
    qty = float(data.get("qty") or data.get("quantity") or data.get("amount") or 0.0)
    leverage = max(float(data.get("leverage") or 5.0), 1.0)
    if entry_price <= 0:
        return None
    if qty <= 0:
        qty = 1.0
    initial_margin_usdt = (entry_price * qty) / leverage
    if initial_margin_usdt <= 0:
        return None
    unrealized_pnl = (
        (current_price - entry_price) * qty if side_u == "LONG"
        else (entry_price - current_price) * qty
    )
    open_fee = entry_price * qty * fee_rate
    est_close_fee = current_price * qty * fee_rate
    return ((unrealized_pnl - open_fee - est_close_fee) / initial_margin_usdt) * 100.0


def evaluate_lobster_tick_emergency_exit(
    position: Any,
    frame_1m: Any,
    frame_3m: Any,
    current_price: float,
    *,
    frame_5m: Any = None,
    **_kwargs,
) -> Optional[Dict[str, Any]]:
    """Sole 2-exit evaluator (NO percentage hard stop, NO 5M EMA5 hold veto, 100% symmetric LONG/SHORT):
    Exit A (direct highest priority): 7-tier progressive anti-washout margin Net ROI trailing TP.
    Exit B (before +3.0% activation): Closed-bar 1M KC midline cross exit + Tick-level opposite 1M outer band collapse.
    """
    side_u = str(
        position.get("side") if isinstance(position, dict) else getattr(position.side, "value", position.side)
    ).upper()
    if side_u not in {"LONG", "SHORT"} or not (math.isfinite(current_price) and current_price > 0):
        return None
    data = (
        position if isinstance(position, dict)
        else position.to_dict() if callable(getattr(position, "to_dict", None))
        else vars(position)
    )
    entry_price = float(data.get("entry_price") or 0.0)
    leverage = max(float(data.get("leverage") or 5.0), 1.0)
    if entry_price <= 0:
        return None
    extra = position.get("extra") if isinstance(position, dict) else getattr(position, "extra", None)
    if not isinstance(extra, dict):
        extra = {}

    # 發單防重入保護：若已有緊急平倉單在途，直接略過避免毫秒級重複送單
    if extra.get("exit_in_flight") is True:
        return None

    closed_1m = _closed_rows(frame_1m)
    mid_1m = float(closed_1m["kc_middle"].iloc[-1]) if (closed_1m is not None and "kc_middle" in closed_1m.columns) else 0.0
    c1 = float(closed_1m["close"].iloc[-1]) if (closed_1m is not None and "close" in closed_1m.columns) else 0.0
    side_zh = "平多" if side_u == "LONG" else "平空"
    _entry_ts_ms_guard = _extract_entry_ts_ms(position)

    atr_1m = float(closed_1m["atr"].iloc[-1]) if (closed_1m is not None and "atr" in closed_1m.columns) else 0.0
    atr_1m_valid = math.isfinite(atr_1m) and atr_1m > 0

    net_roi_pct = compute_position_net_roi_pct(position, current_price)

    # ── 【第一層：最高緊急級】盤中單根/雙根反向大瀑布熔斷 & -8.0% ROE 硬止損天花板 ──
    # (1) 盤中反向大瀑布（Intrabar Tick Trigger，含開倉當根防誤殺保護與 ATR 缺失 0.9% 降級）
    live_row = frame_1m.iloc[-1] if (frame_1m is not None and len(frame_1m) >= 1) else None
    if live_row is not None:
        try:
            _live_ts_raw = float(live_row.get("timestamp", 0.0) or 0.0)
            _live_ts_ms = int(_live_ts_raw * 1000.0) if 0 < _live_ts_raw < 1e11 else int(_live_ts_raw)
        except (TypeError, ValueError):
            _live_ts_ms = 0
        try:
            _live_open = float(live_row.get("open", current_price) or current_price)
        except (TypeError, ValueError):
            _live_open = current_price

        is_entry_bar = (_entry_ts_ms_guard > 0 and _live_ts_ms > 0 and _live_ts_ms <= _entry_ts_ms_guard)
        ref_open = entry_price if is_entry_bar else _live_open
        adverse_body_curr = (ref_open - current_price) if side_u == "LONG" else (current_price - ref_open)
        adverse_pct_curr = (adverse_body_curr / ref_open) if ref_open > 0 else 0.0

        single_waterfall = (
            (adverse_body_curr >= 1.5 * atr_1m) if atr_1m_valid else False
        ) or (adverse_pct_curr >= 0.009)

        # 雙根合計反向瀑布（前一根已收盤須為開倉後才收盤）
        two_bar_waterfall = False
        if atr_1m_valid and not is_entry_bar and adverse_body_curr > 0 and closed_1m is not None and len(closed_1m) >= 1:
            _prev_row = closed_1m.iloc[-1]
            # 若 live_row 本身也是 closed，則前一根是 iloc[-2]
            if len(closed_1m) >= 2 and _live_ts_ms > 0:
                try:
                    _c_last_ts = float(closed_1m["timestamp"].iloc[-1])
                    _c_last_ms = int(_c_last_ts * 1000.0) if 0 < _c_last_ts < 1e11 else int(_c_last_ts)
                    if _c_last_ms == _live_ts_ms:
                        _prev_row = closed_1m.iloc[-2]
                except (TypeError, ValueError, KeyError):
                    pass
            try:
                _p_ts_raw = float(_prev_row.get("timestamp", 0.0) or 0.0)
                _p_ts_ms = int(_p_ts_raw * 1000.0) if 0 < _p_ts_raw < 1e11 else int(_p_ts_raw)
                _p_open = float(_prev_row.get("open", 0.0) or 0.0)
                _p_close = float(_prev_row.get("close", 0.0) or 0.0)
                _prev_after_entry = (_entry_ts_ms_guard <= 0) or (_p_ts_ms > _entry_ts_ms_guard)
                _prev_adverse = (_p_open - _p_close) if side_u == "LONG" else (_p_close - _p_open)
                if _prev_after_entry and _prev_adverse > 0 and (_prev_adverse + adverse_body_curr) >= 2.0 * atr_1m:
                    two_bar_waterfall = True
            except (TypeError, ValueError):
                pass

        mid_1m_val = float(live_row.get("kc_middle", 0.0) or 0.0)
        mid_break_waterfall = (
            atr_1m_valid
            and mid_1m_val > 0
            and adverse_body_curr >= 1.2 * atr_1m
            and ((side_u == "LONG" and current_price < mid_1m_val) or (side_u == "SHORT" and current_price > mid_1m_val))
        )
        if ENABLE_1M_WATERFALL_EXIT and (single_waterfall or two_bar_waterfall or mid_break_waterfall):
            extra["exit_in_flight"] = True
            return {
                "reason": f"EXIT_INTRABAR_WATERFALL_{side_u}",
                "zh_label": f"盤中反向大瀑布即時{side_zh}",
                "exit_category": "EMERGENCY_WATERFALL_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "reduceOnly": True,
                "order_type": "MARKET",
                "trigger_emergency_cooldown": bool(net_roi_pct is not None and net_roi_pct < 0),
            }

    # (2) 固定百分比硬止損（已依規則關閉 ENABLE_FIXED_HARD_SL_8PCT = False，保留原碼可一鍵回退）
    if ENABLE_FIXED_HARD_SL_8PCT and net_roi_pct is not None and math.isfinite(net_roi_pct) and net_roi_pct <= -8.0:
        extra["exit_in_flight"] = True
        return {
            "reason": "EXIT_HARD_SL_ROE_8PCT",
            "zh_label": f"硬止損(-8%ROE)強制{side_zh}",
            "exit_category": "HARD_STOP_LOSS",
            "direct_market_exit": True,
            "reduce_only": True,
            "reduceOnly": True,
            "order_type": "MARKET",
            "net_roi_pct": net_roi_pct,
            "trigger_emergency_cooldown": True,
        }

    # (2.5) 3M 級別大瀑布／急跌即時應對（空單加速保利與反彈保護；多單破位加速認錯）
    wf_ev = _evaluate_waterfall_flash_crash_exit(side_u, current_price, frame_3m, frame_5m, net_roi_pct, extra)
    if wf_ev is not None:
        return wf_ev

    # ── 【第二層：利潤保護級】3% 起步階梯移動鎖利（3->1, 5->2, 7->4, 8->5, >10% 回撤40%）──
    if net_roi_pct is not None and math.isfinite(net_roi_pct):
        pos_key = str(
            (position.get("position_uid") or position.get("position_id") or _entry_ts_ms_guard)
            if isinstance(position, dict)
            else (getattr(position, "position_uid", "") or getattr(position, "position_id", "") or _entry_ts_ms_guard)
        )
        if pos_key and extra.get("_peak_roi_pos_key") != pos_key:
            extra["_peak_roi_pos_key"] = pos_key
            extra["peak_net_roi_pct"] = 0.0
            extra["current_lock_floor_roi"] = 0.0
            extra["highest_lock_floor_roe"] = 0.0
            extra["stage_b_locked"] = False
            extra["lock_tier"] = 0
            extra["lock_floor_pct"] = 0.0

        peak_net_roi_pct = max(float(extra.get("peak_net_roi_pct") or 0.0), net_roi_pct)
        extra["peak_net_roi_pct"] = round(peak_net_roi_pct, 4)
        extra["current_net_roi_pct"] = round(net_roi_pct, 4)
        if peak_net_roi_pct >= 4.0:
            extra["stage_b_locked"] = True

        atr_1m_val = 0.0
        if frame_1m is not None and not frame_1m.empty and len(frame_1m) >= 2:
            try:
                _tr = (frame_1m["high"].astype(float) - frame_1m["low"].astype(float)).tail(14)
                atr_1m_val = float(_tr.mean()) if len(_tr) > 0 else 0.0
            except Exception:
                atr_1m_val = 0.0
        atr_roe = ((atr_1m_val / entry_price) * leverage * 100.0) if (entry_price > 0 and atr_1m_val > 0 and leverage > 0) else 0.0

        tier, milestone, raw_lock_roe = compute_step_lock_tier_and_floor(peak_net_roi_pct, atr_roe=atr_roe)
        prev_highest_lock = float(extra.get("highest_lock_floor_roe") or 0.0)
        current_lock_floor_roi = round(max(prev_highest_lock, raw_lock_roe), 2) if tier > 0 else 0.0
        if current_lock_floor_roi > prev_highest_lock:
            extra["highest_lock_floor_roe"] = current_lock_floor_roi
        re_cnt = int(extra.get("re_entry_count_in_wave") or 0)
        extra["lock_tier"] = tier
        extra["lock_floor_pct"] = current_lock_floor_roi
        extra["current_lock_floor_roi"] = current_lock_floor_roi
        lock_price = _compute_lock_floor_price(side_u, entry_price, leverage, current_lock_floor_roi) if tier > 0 else 0.0
        extra["dynamic_lock_floor_price"] = lock_price
        extra["net_roi_profit_lock_state"] = {
            "active": tier > 0,
            "tier": tier,
            "hard_stop_roe_pct": -8.0,
            "peak_net_roi": round(peak_net_roi_pct, 2),
            "current_net_roi": round(net_roi_pct, 2),
            "locked_roi_floor": current_lock_floor_roi,
            "current_lock_floor_roi": current_lock_floor_roi,
            "highest_lock_floor_roe": float(extra.get("highest_lock_floor_roe") or 0.0),
            "stage_b_locked": bool(extra.get("stage_b_locked", False)),
            "lock_floor_price": lock_price,
            "re_entry_count_in_wave": re_cnt,
            "rule": (
                f"3M/5M 結構破壞監控中 ＋ 階梯鎖利｜第{tier}階（最高淨ROI +{peak_net_roi_pct:.2f}% / 鎖利底線 +{current_lock_floor_roi:.2f}%）"
                if tier > 0
                else f"3M/5M 結構破壞監控中 ＋ 階梯鎖利（最高淨ROI +{peak_net_roi_pct:.2f}% / 需達 +4.0%）"
            ),
        }

        if ENABLE_PLAN_B_EMA10_DIRECTION_EXIT:
            # 作法 B 保護性防線 1：浮盈曾達 +6.0% 後啟動 +1.0% 保本防線，不因小幅鎖利早平
            be_active = peak_net_roi_pct >= PLAN_B_BREAKEVEN_TRIGGER_ROE
            be_floor = PLAN_B_BREAKEVEN_FLOOR_ROE if be_active else 0.0
            extra["current_lock_floor_roi"] = be_floor
            extra["net_roi_profit_lock_state"]["rule"] = (
                f"硬止損 -8.0%｜作法B保本防線啟動（最高 +{peak_net_roi_pct:.2f}% / 保本底線 +{be_floor:.1f}%）"
                if be_active
                else f"硬止損 -8.0%｜作法B改方向平倉（最高 +{peak_net_roi_pct:.2f}% / 達+{PLAN_B_BREAKEVEN_TRIGGER_ROE:.0f}%啟動保本）"
            )
            if be_active and net_roi_pct <= be_floor:
                extra["exit_in_flight"] = True
                return {
                    "reason": "EXIT_PLAN_B_BREAKEVEN_GUARD",
                    "zh_label": f"作法B浮盈保本防線(+{be_floor:.1f}%){side_zh}",
                    "exit_category": "BREAKEVEN_GUARD_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "reduceOnly": True,
                    "order_type": "MARKET",
                    "peak_net_roi_pct": peak_net_roi_pct,
                    "net_roi_pct": net_roi_pct,
                }
        else:
            if tier >= 1 and peak_net_roi_pct >= 4.0 and current_lock_floor_roi > 0.0:
                # 雙層抗插針＋急跌保護：
                # 副觸發：盤中瞬間超跌鎖利線 1.5% ROE -> 不等 1M 收盤即急跌保護平倉
                if net_roi_pct <= (current_lock_floor_roi - 1.5):
                    extra["exit_in_flight"] = True
                    return {
                        "reason": "EXIT_TRAILING_PROFIT_LOCK_CRASH",
                        "zh_label": f"階梯鎖利急跌保護(保+{current_lock_floor_roi:.2f}%){side_zh}",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "reduceOnly": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                        "locked_roi_floor": current_lock_floor_roi,
                    }
                # 主觸發：以已收盤 1M K 棒收盤跌破鎖利線確認（抗假插針）
                closed_1m_net_roi = net_roi_pct
                if frame_1m is not None and not frame_1m.empty and entry_price > 0 and leverage > 0:
                    try:
                        c1m = float(frame_1m["close"].iloc[-1])
                        raw_1m = ((c1m - entry_price) / entry_price) if side_u == "LONG" else ((entry_price - c1m) / entry_price)
                        closed_1m_net_roi = (raw_1m - 0.001) * leverage * 100.0
                    except Exception:
                        closed_1m_net_roi = net_roi_pct
                if closed_1m_net_roi <= current_lock_floor_roi:
                    extra["exit_in_flight"] = True
                    return {
                        "reason": "EXIT_TRAILING_PROFIT_LOCK",
                        "zh_label": f"階梯移動鎖利收盤確認(保+{current_lock_floor_roi:.2f}%){side_zh}",
                    "exit_category": "PROFIT_LOCK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "reduceOnly": True,
                    "order_type": "MARKET",
                    "tier": tier,
                    "peak_net_roi_pct": peak_net_roi_pct,
                    "net_roi_pct": net_roi_pct,
                    "current_lock_floor_roi": current_lock_floor_roi,
                }

            # ── 【V3 分批止盈（觸及 1M KC 外軌且淨 ROE >= +2.5% 先平 50% ＋ 剩餘移至 +0.8% 保本）】──
            if ENABLE_V3_PARTIAL_TP_AND_STAGNATION and not bool(extra.get("v3_partial_tp_done")) and net_roi_pct >= V3_PARTIAL_TP_MIN_ROE:
                _u1 = float(closed_1m["kc_upper"].iloc[-1]) if (closed_1m is not None and len(closed_1m) >= 1 and "kc_upper" in closed_1m.columns) else 0.0
                _l1 = float(closed_1m["kc_lower"].iloc[-1]) if (closed_1m is not None and len(closed_1m) >= 1 and "kc_lower" in closed_1m.columns) else 0.0
                _hit_outer = (side_u == "LONG" and _u1 > 0 and current_price >= _u1) or (side_u == "SHORT" and _l1 > 0 and current_price <= _l1)
                if _hit_outer:
                    _qty_pos = abs(float((position.get("qty") if isinstance(position, dict) else getattr(position, "qty", 0.0)) or 0.0))
                    _rem_notional = (_qty_pos * 0.5) * current_price if _qty_pos > 0 else 999.0
                    _close_ratio = 0.5 if _rem_notional >= V3_MIN_REMAINING_NOTIONAL_USDT else 1.0
                    extra["v3_partial_tp_done"] = True
                    extra["highest_lock_floor_roe"] = max(float(extra.get("highest_lock_floor_roe") or 0.0), V3_PARTIAL_TP_BREAKEVEN_FLOOR)
                    extra["current_lock_floor_roi"] = max(float(extra.get("current_lock_floor_roi") or 0.0), V3_PARTIAL_TP_BREAKEVEN_FLOOR)
                    if _close_ratio >= 1.0:
                        extra["exit_in_flight"] = True
                    return {
                        "reason": "EXIT_V3_PARTIAL_TP_50PCT",
                        "zh_label": f"V3外軌分批止盈({int(_close_ratio*100)}%)並移保本+{V3_PARTIAL_TP_BREAKEVEN_FLOOR:.1f}%",
                        "exit_category": "PARTIAL_PROFIT_LOCK_EXIT",
                        "close_ratio": _close_ratio,
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "reduceOnly": True,
                        "order_type": "MARKET",
                        "net_roi_pct": net_roi_pct,
                    }

            # ── 【真峰谷三點樞紐及時獲利了結（峰值 >= +2.0% 才啟動，成本區回踩不平倉）】──
            pv_ev = _evaluate_true_peak_valley_pivot_exit(side_u, closed_1m, peak_net_roi_pct, extra)
            if pv_ev is not None:
                return pv_ev

            # ── 【V3 時間／停滯出場（持倉滿 18 根 1M K 線仍無動能推進 |ROE| < 1.0% 提早離場）】──
            if ENABLE_V3_PARTIAL_TP_AND_STAGNATION and _entry_ts_ms_guard > 0 and frame_1m is not None and len(frame_1m) >= 1 and "timestamp" in frame_1m.columns:
                try:
                    _t1_raw = float(frame_1m["timestamp"].iloc[-1])
                    _curr_ts_1m = int(_t1_raw * 1000.0) if (0 < _t1_raw < 1e11) else int(_t1_raw)
                except (TypeError, ValueError, IndexError):
                    _curr_ts_1m = 0
                if _curr_ts_1m > _entry_ts_ms_guard:
                    _bars_held_1m = (_curr_ts_1m - _entry_ts_ms_guard) // 60_000
                    if _bars_held_1m >= V3_STAGNATION_BARS and abs(net_roi_pct) < 1.0:
                        extra["exit_in_flight"] = True
                        return {
                            "reason": "EXIT_V3_STAGNATION_EXIT",
                            "zh_label": f"V3停滯超時({int(_bars_held_1m)}根無動能)提前{side_zh}",
                            "exit_category": "STAGNATION_EXIT",
                            "direct_market_exit": True,
                            "reduce_only": True,
                            "reduceOnly": True,
                            "order_type": "MARKET",
                            "net_roi_pct": net_roi_pct,
                        }

            # ── 【第二層附加：3M EMA3 收斂單向防守（低浮盈提前平倉 / 高浮盈單向收緊鎖利線）】──
            conv_ev = _evaluate_3m_ema3_convergence_defense(side_u, frame_3m, net_roi_pct, tier, extra)
            if conv_ev is not None:
                return conv_ev

    # ── 【第三層：趨勢護航級】雙線分階段動態護城河（5M EMA5 深層防洗 ↔ 3M EMA3 高檔轉折鎖利，多空 100% 對稱）──
    closed_3m_pre = _closed_rows(frame_3m)
    closed_5m_pre = _closed_rows(frame_5m)
    e3_c = e3_p = 0.0
    e3_valid = False
    if closed_3m_pre is not None and len(closed_3m_pre) >= 2:
        try:
            _e3_pre_s = (
                closed_3m_pre["ema3"].astype(float)
                if "ema3" in closed_3m_pre.columns
                else closed_3m_pre["close"].astype(float).ewm(span=3, adjust=False).mean()
            )
            _c3, _p3 = float(_e3_pre_s.iloc[-1]), float(_e3_pre_s.iloc[-2])
            if math.isfinite(_c3) and math.isfinite(_p3) and _c3 > 0 and _p3 > 0:
                e3_c, e3_p, e3_valid = _c3, _p3, True
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    e5_c = e5_p = 0.0
    e5_valid = False
    if closed_5m_pre is not None and len(closed_5m_pre) >= 2:
        try:
            _e5_pre_s = (
                closed_5m_pre["ema10"].astype(float)
                if "ema10" in closed_5m_pre.columns
                else closed_5m_pre["close"].astype(float).ewm(span=10, adjust=False).mean()
            )
            _c5, _p5 = float(_e5_pre_s.iloc[-1]), float(_e5_pre_s.iloc[-2])
            if math.isfinite(_c5) and math.isfinite(_p5) and _c5 > 0 and _p5 > 0:
                e5_c, e5_p, e5_valid = _c5, _p5, True
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # ── 【純粹 3M 領先結構破壞平倉（唯一虧損認錯條件，含剛開倉 3M 緩衝保護，多空 100% 對稱）】──
    if closed_3m_pre is not None and len(closed_3m_pre) >= 2 and "kc_middle" in closed_3m_pre.columns:
        try:
            m3_c = float(closed_3m_pre["kc_middle"].iloc[-1])
            m3_p = float(closed_3m_pre["kc_middle"].iloc[-2])
            c3_c = float(closed_3m_pre["close"].iloc[-1])
            c3_p = float(closed_3m_pre["close"].iloc[-2])
            e7_3_s = (
                closed_3m_pre["ema7"].astype(float)
                if "ema7" in closed_3m_pre.columns
                else closed_3m_pre["close"].astype(float).ewm(span=7, adjust=False).mean()
            )
            e7_3_c = float(e7_3_s.iloc[-1])
            # 剛開倉緩衝保護：若仍在進場後前 1~2 根 3M 內且領先結構未明確反轉，不輕易平倉
            _bars_held_3m = 99
            if _entry_ts_ms_guard > 0 and "timestamp" in closed_3m_pre.columns:
                _t3_raw = float(closed_3m_pre["timestamp"].iloc[-1])
                _t3_ms = int(_t3_raw * 1000.0) if (0 < _t3_raw < 1e11) else int(_t3_raw)
                if _t3_ms > 0:
                    _bars_held_3m = max(0, (_t3_ms - _entry_ts_ms_guard) // 180_000)

            if all(math.isfinite(v) and v > 0 for v in (m3_c, m3_p, c3_c, c3_p, e7_3_c)):
                if side_u == "LONG":
                    struct_turned = m3_c < m3_p
                    two_bars_below = (c3_c < m3_c) and (c3_p < m3_p)
                    ema7_below_ema10 = bool(e5_valid and e7_3_c < e5_c)
                    if struct_turned and (c3_c < m3_c):
                        if _bars_held_3m >= MIN_HOLD_3M_BARS_BEFORE_STRUCT_EXIT or struct_turned:
                            extra["exit_in_flight"] = True
                            return {
                                "reason": "EXIT_3M_STRUCTURE_BREAK_LONG",
                                "zh_label": "結構破壞平多(3M領先結構反轉)",
                                "exit_category": "STRUCTURE_BREAK_EXIT",
                                "direct_market_exit": True,
                                "reduce_only": True,
                                "reduceOnly": True,
                                "order_type": "MARKET",
                            }
                else:
                    struct_turned = m3_c > m3_p
                    two_bars_above = (c3_c > m3_c) and (c3_p > m3_p)
                    ema7_above_ema10 = bool(e5_valid and e7_3_c > e5_c)
                    if struct_turned and (c3_c > m3_c):
                        if _bars_held_3m >= MIN_HOLD_3M_BARS_BEFORE_STRUCT_EXIT or struct_turned:
                            extra["exit_in_flight"] = True
                            return {
                                "reason": "EXIT_3M_STRUCTURE_BREAK_SHORT",
                                "zh_label": "結構破壞平空(3M領先結構反轉)",
                                "exit_category": "STRUCTURE_BREAK_EXIT",
                                "direct_market_exit": True,
                                "reduce_only": True,
                                "reduceOnly": True,
                                "order_type": "MARKET",
                            }
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # ── 【A 方案第一階段：3M EMA3 穿越黑色 3M KC 中軌轉向平倉（先平倉、登記 PendingReversal，不直接反手）】──
    try:
        from core.services.pending_reversal_gate import (
            ENABLE_TWO_STAGE_REVERSAL_PLAN_A,
            detect_3m_ema3_kc_mid_cross,
        )
    except Exception:
        ENABLE_TWO_STAGE_REVERSAL_PLAN_A = False
        detect_3m_ema3_kc_mid_cross = None

    if ENABLE_TWO_STAGE_REVERSAL_PLAN_A and detect_3m_ema3_kc_mid_cross is not None and closed_3m_pre is not None:
        cross_dir = detect_3m_ema3_kc_mid_cross(closed_3m_pre)
        if (side_u == "LONG" and cross_dir == "SHORT") or (side_u == "SHORT" and cross_dir == "LONG"):
            extra["exit_in_flight"] = True
            return {
                "reason": f"EXIT_3M_EMA3_KC_MID_REVERSAL_{side_u}",
                "zh_label": f"A方案3M EMA3穿中軌轉向{side_zh}",
                "exit_category": "TWO_STAGE_REVERSAL_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "reduceOnly": True,
                "order_type": "MARKET",
                "register_pending_reversal_side": cross_dir,
            }

    if c1 > 0 and e5_valid:
        peak_roe_latched = float(extra.get("peak_net_roi_pct") or 0.0)
        stage_b_locked = bool(extra.get("stage_b_locked", False)) or (peak_roe_latched >= 5.0)
        if stage_b_locked:
            extra["stage_b_locked"] = True
        if ENABLE_PLAN_B_EMA10_DIRECTION_EXIT or (not stage_b_locked):
            # 階段 A（低浮盈防洗期 peak_roe < 5.0%）：以已收盤 K 線確認突破 5M EMA10（含緩衝比例）才平倉
            buf_5m = max((0.25 * atr_1m) if atr_1m_valid else 0.0, e5_c * EXIT_EMA_BREAK_BUFFER_PCT)
            deadzone_5m = (0.02 * atr_1m) if atr_1m_valid else 0.0
            if side_u == "SHORT":
                # 順勢擴張時單向往下推 3M EMA3 移動停利線，不因乖離大提前全平
                if e3_valid and e3_c < e3_p and c1 < e3_c:
                    update_expansion_3m_ema3_trail("SHORT", e3_c, extra)
                if e5_c <= (e5_p + deadzone_5m) or c1 < (e5_c + e5_c * EXIT_EMA_BREAK_BUFFER_PCT):
                    extra["htf_hold_status"] = "HOLD_5M_EMA10_DEEP_MOAT_INTACT"
                    return None
                if c1 >= (e5_c + e5_c * EXIT_EMA_BREAK_BUFFER_PCT) and e5_c > (e5_p + deadzone_5m):
                    extra["exit_in_flight"] = True
                    return {
                        "reason": "EXIT_5M_EMA10_DIRECTION_REVERSED_SHORT",
                        "zh_label": "5M EMA10明確改方向平空",
                        "exit_category": "STRUCTURE_BREAK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "reduceOnly": True,
                        "order_type": "MARKET",
                    }
            else:
                if e3_valid and e3_c > e3_p and c1 > e3_c:
                    update_expansion_3m_ema3_trail("LONG", e3_c, extra)
                if e5_c >= (e5_p - deadzone_5m) or c1 > (e5_c - e5_c * EXIT_EMA_BREAK_BUFFER_PCT):
                    extra["htf_hold_status"] = "HOLD_5M_EMA10_DEEP_MOAT_INTACT"
                    return None
                if c1 <= (e5_c - e5_c * EXIT_EMA_BREAK_BUFFER_PCT) and e5_c < (e5_p - deadzone_5m):
                    extra["exit_in_flight"] = True
                    return {
                        "reason": "EXIT_5M_EMA10_DIRECTION_REVERSED_LONG",
                        "zh_label": "5M EMA10明確改方向平多",
                        "exit_category": "STRUCTURE_BREAK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "reduceOnly": True,
                        "order_type": "MARKET",
                    }
        else:
            # 階段 B（高浮盈敏銳鎖利期，鎖定一旦 peak_roe >= 5.0%）：切換為 3M EMA3 抓轉折 ＋ 5M EMA5 兜底
            buf_3m = (0.2 * atr_1m) if atr_1m_valid else 0.0
            if side_u == "SHORT":
                if (e3_valid and e3_c > e3_p and c1 > (e3_c + buf_3m)) or (c1 > e5_c):
                    extra["exit_in_flight"] = True
                    return {
                        "reason": "EXIT_PROFIT_3M_EMA3_TURN_SHORT",
                        "zh_label": "高浮盈3M EMA3轉折鎖利平空",
                        "exit_category": "PROFIT_TURN_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "reduceOnly": True,
                        "order_type": "MARKET",
                    }
            else:
                if (e3_valid and e3_c < e3_p and c1 < (e3_c - buf_3m)) or (c1 < e5_c):
                    extra["exit_in_flight"] = True
                    return {
                        "reason": "EXIT_PROFIT_3M_EMA3_TURN_LONG",
                        "zh_label": "高浮盈3M EMA3轉折鎖利平多",
                        "exit_category": "PROFIT_TURN_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "reduceOnly": True,
                        "order_type": "MARKET",
                    }
    elif c1 > 0 and e3_valid:
        # 向下相容（未提供 5M 資料時退回 3M EMA3 結構護城河）
        moat_buf = (0.3 * atr_1m) if atr_1m_valid else 0.0
        if side_u == "SHORT":
            if e3_c <= e3_p and c1 < (e3_c - moat_buf):
                extra["htf_hold_status"] = "HOLD_3M_EMA3_MOAT_INTACT"
                return None
            if c1 >= (e3_c - moat_buf) and (e3_c > e3_p or c1 > e3_c):
                extra["exit_in_flight"] = True
                return {
                    "reason": "EXIT_3M_EMA3_STRUCTURE_REVERSAL_SHORT",
                    "zh_label": "3M EMA3結構反轉平空",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "reduceOnly": True,
                    "order_type": "MARKET",
                }
        else:
            if e3_c >= e3_p and c1 > (e3_c + moat_buf):
                extra["htf_hold_status"] = "HOLD_3M_EMA3_MOAT_INTACT"
                return None
            if c1 <= (e3_c + moat_buf) and (e3_c < e3_p or c1 < e3_c):
                extra["exit_in_flight"] = True
                return {
                    "reason": "EXIT_3M_EMA3_STRUCTURE_REVERSAL_LONG",
                    "zh_label": "3M EMA3結構反轉平多",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "reduceOnly": True,
                    "order_type": "MARKET",
                }

    return None


def evaluate_lobster_three_layer_exit(
    frame_1m: Any,
    position: Any,
    current_price: float,
    *,
    frame_3m: Any = None,
    frame_5m: Any = None,
    frame_15m: Any = None,
    now_ms: Any = None,
    min_notional: float = 5.0,
    **_kwargs,
) -> Tuple[Optional[str], float, Dict[str, Any]]:
    """Evaluate sole 2-exit system (7-tier direct trailing TP + 1M mid cross / opposite outer collapse)."""
    emergency_ev = evaluate_lobster_tick_emergency_exit(
        position, frame_1m, frame_3m, float(current_price or 0.0), frame_5m=frame_5m,
    )
    if emergency_ev is not None:
        _ratio = float(emergency_ev.get("close_ratio", 1.0) or 1.0)
        return str(emergency_ev["reason"]), _ratio, {
            "stage": -1,
            "exit_reason": emergency_ev["reason"],
            **emergency_ev,
        }

    # Closed 1M KC/ATR exit authority must run in the sole Lobster exit funnel.
    # Earlier fallbacks could evaluate only 3M/5M structure and silently miss
    # a confirmed opposite long/short body that the monitor already classified.
    try:
        from core.services.lobster_kc_exit_monitor import evaluate_lobster_kc_exit

        side = str(
            position.get("side")
            if isinstance(position, dict)
            else getattr(position.side, "value", position.side)
        ).upper()
        closed_ev = evaluate_lobster_kc_exit(
            frame_1m,
            side,
            position,
            frame_3m=frame_3m,
            now_ms=now_ms,
        )
        if closed_ev is not None:
            reason = str(closed_ev.get("reason") or "EXIT_BY_LOBSTER_1M_KC_EXIT")
            extra = (
                position.get("extra")
                if isinstance(position, dict)
                else getattr(position, "extra", None)
            )
            if not isinstance(extra, dict):
                extra = {}
                if isinstance(position, dict):
                    position["extra"] = extra
                else:
                    position.extra = extra
            extra["exit_in_flight"] = True
            return reason, 1.0, {
                "stage": 0,
                "exit_reason": reason,
                "lobster_closed_1m_evidence": closed_ev,
                **closed_ev,
            }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        pass

    return None, 0.0, {"reason": "HOLD", "no_hard_stop_mode": True}
