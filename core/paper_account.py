from core.services.exits.entry_atr_protection import initialize_atr_protection, valid_entry_atr, enforce_atr_protection
from core.services.exits.staged_risk_service import staged_enabled
from core.services.exits.hard_stop_service import (
    POSITION_HARD_STOPS_ENABLED,
    enforce_hard_stop,
)
import json
import asyncio
import math
import os
import time
import re
from datetime import datetime
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo
import pandas as pd

from core.config import (
    INITIAL_BALANCE,
    TAKER_FEE_RATE,
    SLIPPAGE_PCT,
    MAX_DAILY_LOSS_PCT,
    MIN_OPEN_SIGNAL_SCORE,
    ENABLE_TRAILING_STOP,
    ENABLE_EARLY_PROFIT_GUARD,
    ENABLE_PROFIT_GIVEBACK_EXIT,
    EARLY_PROFIT_GUARD_TRIGGER_PCT,
    EARLY_PROFIT_GUARD_EXIT_PCT,
    BOUNCE_EARLY_PROFIT_GUARD_TRIGGER_PCT,
    BOUNCE_EARLY_PROFIT_GUARD_EXIT_PCT,
    TRAILING_TRIGGER_PCT,
    TRAILING_CALLBACK_PCT,
    NET_PROFIT_GUARANTEE_BUFFER,
    ENABLE_PROFIT_BANK,
    PROFIT_BANK_TRIGGER_PCT,
    PROFIT_BANK_LOCK_PCT,
    PROFIT_BANK_CAPTURE_RATIO,
    get_profit_bank_capture_ratio,
    PROFIT_BANK_MIN_STEP_PCT,
    get_trailing_pullback_pct,
    PROFIT_ALERT_GIVEBACK_RATIO,
    PROFIT_ALERT_MIN_PEAK_PCT,
    PROFIT_ALERT_MIN_NET_PCT,
    get_leverage,
    get_signal_leverage,
    DISABLE_TAKE_PROFIT,
    DISABLE_STOP_LOSS,
    CONTINUOUS_PIVOT_ONLY,
    CONTINUOUS_OUTER_RAIL_EXIT_ONLY,
    ONLY_CLOSE_ON_PROFIT,
    ONLY_CLOSE_ON_PROFIT_MIN_NET_USDT,
    CLOSE_ON_PROFIT_MIN_PNL_TO_FEE_RATIO,
    ENABLE_24H_TIME_FILTER,
    MAX_ACCEPTABLE_LOSS_PCT,
    MAX_POSITION_MARGIN_LOSS_RATIO,
    cap_stop_loss_to_margin_risk,
    PARTIAL_CLOSE_THRESHOLDS,
    CONTRARIAN_TRAILING_TRIGGER_PCT,
    TRAILING_TRIGGER_R_MULT,
    TRAILING_CALLBACK_R_MULT,
    ENABLE_DCA_LIMIT,
    DCA_STAGE_DEPTHS,
    PAPER_MAKER_FILL_PENETRATION_PCT,
    SUPPORT_PULLBACK_RECLAIM_ATR_MULT,
    SUPPORT_PULLBACK_RECLAIM_MIN_SEC,
    SUPPORT_PULLBACK_MAX_ADVERSE_ATR_MULT,
    PAPER_SUPPORT_PULLBACK_REQUIRE_RECLAIM,
    TREND_EXTENSION_GUARD_TRIGGER_PCT, TREND_EXTENSION_GUARD_EXIT_PCT,
    TREND_EXTENSION_MIN_CAPTURE_RATIO,
    get_bounce_capture_ratio,
    STRUCTURED_NET_RR_FILTER_ENABLED, STRUCTURED_MIN_NET_REWARD_RISK, STRUCTURED_NET_RR_HARD_FLOOR,
    BOUNCE_NO_FOLLOW_THROUGH_SEC,
    BOUNCE_NO_FOLLOW_THROUGH_MIN_MFE_PCT,
    MIN_SL_DISTANCE_PCT,
    STOP_LOSS_MULTIPLIER,
    ENABLE_PROFIT_LOCK_USDT,
    PROFIT_LOCK_FEE_MULTIPLIER,
    PROFIT_LOCK_LADDER_STEP_USDT,
    PROFIT_LOCK_TREND_LADDER_STEP_USDT,
    PROFIT_LOCK_ATR_BUFFER_MULTIPLIER,
    PROFIT_LOCK_GIVEBACK_USDT,
    PROFIT_LOCK_BASE_MARGIN_USDT,
    OUTER_RUN_NET_GIVEBACK_USDT,
    PROFIT_LOCK_TRIGGER_USDT,
    PROFIT_LOCK_FLOOR_USDT,
    PROFIT_LOCK_TRAIL_RATIO,
    PROFIT_LOCK_MIN_STEP_USDT,
    ENABLE_FIXED_PROFIT_LOCK_PCT,
    FIXED_PROFIT_LOCK_TRIGGER_PCT,
    FIXED_PROFIT_LOCK_FLOOR_PCT,
    ENABLE_FIXED_PROFIT_LOCK_LADDER,
    FIXED_PROFIT_LOCK_LADDER_STEP_PCT,
    FIXED_PROFIT_LOCK_LADDER_FIRST_PCT,
    ENABLE_BOUNCE_TARGET_EXIT,
    EXHAUSTION_SNIPER_GRACE_SEC, EXHAUSTION_SNIPER_STOP_LOSS_PCT,
    ENABLE_RAPID_ADVERSE_DROP, RAPID_ADVERSE_DROP_PCT, RAPID_DROP_COOLDOWN_SEC,
    RAPID_ADVERSE_SPEED_PCT, RAPID_ADVERSE_SPEED_WINDOW_SEC,
    PIVOT_FAILURE_BUFFER_ATR, PIVOT_FAILURE_MIN_PCT,
    PIVOT_TURN_COUNTER_BODY_ATR, PIVOT_TURN_KC_MIDDLE_EXIT, PIVOT_TURN_VOLATILITY_ATR_LIMIT,
)
from core.strategy import compute_net_reward_risk, compute_sl_tp_distance, validate_sl_tp_pair

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
os.makedirs(DATA_DIR, exist_ok=True)
STATE_FILE = os.path.join(DATA_DIR, "paper_account.json")

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
ACCOUNTING_VERSION = 2


def get_profit_lock_scale(margin_usdt: float) -> float:
    """150U 單筆保證金為1倍；倉位放大時鎖利與回吐同比例放大。"""
    margin = float(margin_usdt or 0.0)
    return margin / PROFIT_LOCK_BASE_MARGIN_USDT if margin > 0 else 1.0


def get_profit_lock_giveback_usdt(peak_usdt: float, margin_usdt: float = 0.0) -> float:
    """回吐額取「固定地板」與「峰值 x TRAIL_RATIO」兩者較大值，獲利越大容忍度越寬。"""
    fixed_giveback = PROFIT_LOCK_GIVEBACK_USDT * get_profit_lock_scale(margin_usdt)
    ratio_giveback = max(0.0, float(peak_usdt or 0.0)) * PROFIT_LOCK_TRAIL_RATIO
    return max(fixed_giveback, ratio_giveback)


def get_profit_lock_ladder_step_usdt(
    profit_profile: str = "", wave_regime: str = ""
) -> float:
    is_trend = str(profit_profile or "").upper() == "TREND_EXTENSION" or (
        str(wave_regime or "").upper() == "TREND"
    )
    return (
        PROFIT_LOCK_TREND_LADDER_STEP_USDT
        if is_trend else PROFIT_LOCK_LADDER_STEP_USDT
    )


def get_outer_run_net_giveback_usdt(_margin_usdt: float = 0.0) -> float:
    """OUTER_RUN 最高淨利回吐固定為 1U，不隨保證金或部位金額縮放。"""
    return OUTER_RUN_NET_GIVEBACK_USDT
ENTRY_CONTEXT_KEYS = (
    "account_balance",
    "profit_true_pivot_exit_pending_v1",
    "position_loss_policy",
    "trend_cycle_key",
    "trend_lock_state",
    "staged_profit_lock_state",
    "trend_lock_managed",
    "entry_phase", "d0_event_id", "reference_level", "prior_3_bar_ids",
    "entry_authority", "wait_trigger_id", "wait_trigger",
    "wait_client_order_id", "kc2bar_signal", "kc2bar_signal_id",
    "entry_authority_claim_id", "entry_client_order_id", "position_uuid",
    "trigger_price", "trigger_timestamp",
    "channel_fading_ma3_turn",
    "channel_reverse_wait_ck",
    "channel_pivot_entry", "channel_pivot_middle_reached",
    "channel_pivot_middle_exit_pending", "entry_kc_middle",
    "channel_confirmation_bar_id", "wick_trigger_bar_id",
    "manual_entry", "managed_by_bot", "bot_last_managed_at",
    "channel_favorable_rail_reached",
    "btc_regime_at_entry", "btc_direction_1h_at_entry", "btc_score_penalty",
    "btc_allocation_factor", "btc_pre_penalty_score",
    "raw_signal_score", "btc_adjusted_score", "history_adjusted_score",
    "history_score_multiplier", "pullback_confirmation_score", "entry_mode",
    "is_contrarian_bottom_buy", "initial_sl", "initial_risk", "entry_atr", "signal_atr", "entry_snapshot", "atr_sl", "atr_tp", "atr_protection_version", "chandelier_state", "ratchet_floor", "channel_peak_abnormal",
    "signal_candle_low", "signal_candle_high",
    "channel_turn_low", "channel_turn_high",
    "touch_price", "reclaim_confirmed", "reclaim_wait_sec",
    "profit_profile", "profit_room_pct",
    "bounce_capture_ratio", "bounce_target_pct",
    "structured_net_rr", "high_readiness_low_room",
    "low_room_allocation_factor",
    "dca_stage", "dca_base_price", "dca_original_amount",
    "eligibility_note", "wave_regime", "market_mode", "entry_market_mode",
    "channel_entry_profile", "channel_entry_profile_basis",
    "profit_lock_usdt_v2",
    "profit_lock_tier1_start_usdt", "profit_lock_tier1_floor_usdt",
    "channel_live_ma3_exit_pending", "channel_live_ma3_favorable_bar",
    "channel_live_ma3_turn_exit_pending", "channel_ma3_turn_observed_bar",
    "entry_source",
    "entry_method_authority", "entry_method_signal", "entry_method_bar_id",
    "entry_method_event_id", "entry_method_last_exit_timestamp",
    "mtf_kc_state_machine", "mtf_ltf_atr", "mtf_kc_lower_15m",
    "mtf_kc_upper_15m", "mtf_kc_state", "mtf_normalized_slope",
    "mtf_kc_stop_price", "mtf_peak_favorable_price",
    "is_peak_valley_inflection", "entry_swing_low", "entry_swing_high",
    "entry_kc_width_pct", "pv_peak_price", "pv_trough_price",
    "pv_peak_profit_pct", "pv_trailing_armed",
    "pv_touched_kc_upper", "pv_touched_kc_lower",
    "is_pv_flip", "pv_flip_bar_id", "pv_flip_origin_exit_reason",
)


def get_taipei_now_str(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.now(TAIPEI_TZ).strftime(fmt)


def get_taipei_time_short() -> str:
    return datetime.now(TAIPEI_TZ).strftime("%H:%M:%S")


class PaperAccount:
    """純本地模擬帳戶：不連接任何真實交易所，完全不受幣安測試網伺服器
    穩不穩定影響。刻意跟 BinanceTestnetAccount 維持相同的公開介面（方法
    名稱、參數、async/await、position/trade 欄位結構），engine.py 跟
    services/api.py 完全不用改就能切換，也讓網頁UI顯示邏輯一致。

    跟真實下單最大的差異：
    - MA7 的非 Post-Only 對手價單立即成交並計入滑點；Post-Only/Maker
      限價單則保留在 pending，只有最新價穿越目標價才按掛單價成交，避免
      把Maker掛單錯算成較差價格的Taker成交。
    - 移動停利只實作百分比制（跟 USE_NATIVE_TRAILING_STOP=false 時的
      testnet 邏輯相同公式），沒有「原生Trailing Stop」這種需要真實
      交易所撮合引擎才有意義的分級——紙上帳戶沒有真正的交易所可以掛
      TRAILING_STOP_MARKET。
    - SL/TP 用每輪 update_positions() 拿到的最新價格跟本地記錄的止損/
      止利價比對，價格穿越就在本地直接觸發平倉，不需要真實保護單。
    """

    def __init__(self):
        self.balance = INITIAL_BALANCE
        self.available_balance = INITIAL_BALANCE
        self.realized_pnl = 0.0
        self.unrealized_pnl = 0.0
        self.positions: Dict[str, dict] = {}
        self.position_meta: Dict[str, dict] = {}
        self.pending_limit_orders: Dict[str, dict] = {}
        self.latest_prices: Dict[str, float] = {}
        self.trades: List[dict] = []
        self.logs: List[dict] = []
        self.open_reject_reasons: Dict[str, str] = {}
        self.takeover_shadow_events: List[dict] = []
        self.closing_lock: set = set()
        self.last_closed_at: Dict[str, float] = {}
        self.last_closed_side: Dict[str, str] = {}
        self.channel_profit_reentries: Dict[str, dict] = {}
        self._close_retry_after: Dict[str, float] = {}
        self._auto_close_reject_logged_at: Dict[tuple, float] = {}
        self._rapid_drop_last_price: Dict[str, float] = {}
        self._rapid_drop_window: Dict[str, List[tuple]] = {}
        self._rapid_drop_cooldown: Dict[str, float] = {}
        self.breakout_qualification: Dict[str, dict] = {}
        self.pending_next_bar_wick: Dict[str, dict] = {}
        self.last_consumed_breakout_signal_id: Dict[str, str] = {}
        self.failed_breakout_revalidation: Dict[str, dict] = {}
        self.d0_in_flight_state: Dict[str, dict] = {}
        self.d0_consumed_state: Dict[str, str] = {}
        self.d0_failed_state: Dict[str, str] = {}
        self.d0_quarantine_state: Dict[str, bool] = {}
        self.on_trade_closed: Optional[Callable[[], None]] = None

        self.daily_date: Optional[str] = None
        self.daily_start_balance: float = 0.0
        self.daily_start_realized_pnl: float = 0.0
        self.daily_halt_logged: bool = False

        # 動態附加欄位（entry_filter_last/stats、pullback_outcome_stats、
        # shadow_parameter_*）由 engine.py 用 getattr/setattr 存取，一般
        # Python物件本來就支援動態屬性，不用預先宣告。
        self.pullback_outcome_stats: dict = {}
        self.entry_filter_stats: dict = {}
        self.entry_filter_last: dict = {}
        self.shadow_parameter_stats: dict = {}
        self.shadow_parameter_last: dict = {}
        self.accounting_version: int = ACCOUNTING_VERSION
        self.manual_review: bool = False
        self.reconciliation_required: bool = False
        self.manual_review_reason: str = ""

        self.load_state()

    async def initialize(self) -> None:
        """純本地模擬，不用連線、不用載入交易所市場資料。"""
        self._check_daily_reset()
        restored = False
        from core.services.exits.peak_trailing_exit import channel_initial_stop_disabled, migrate_peak_state
        for symbol, pos in self.positions.items():
            meta = self.position_meta.setdefault(symbol, {})
            if channel_initial_stop_disabled(pos, meta):
                migrate_peak_state(pos, meta)
                restored = True
        if POSITION_HARD_STOPS_ENABLED and not DISABLE_STOP_LOSS:
            for symbol, pos in self.positions.items():
                meta = self.position_meta.setdefault(symbol, {})
                entry_mode = str(
                    pos.get("entry_mode") or meta.get("entry_mode") or ""
                ).upper()
                if entry_mode in ("CHANNEL_SWING", "WILD_SWING"):
                    continue
                if float(pos.get("sl") or 0.0) > 0:
                    continue
                entry_price = float(pos.get("entry_price") or 0.0)
                if entry_price <= 0:
                    continue
                atr = float(pos.get("atr") or meta.get("atr") or entry_price * 0.015)
                sl_distance, _ = compute_sl_tp_distance(entry_price, atr)
                sl_price = (
                    entry_price - sl_distance
                    if pos.get("side") == "LONG"
                    else entry_price + sl_distance
                )
                pos["sl"] = sl_price
                meta["sl"] = sl_price
                meta["atr"] = atr
                if "initial_sl" in pos or "initial_sl" in meta:
                    pos["initial_sl"] = sl_price
                    pos["initial_risk"] = sl_distance
                    meta["initial_sl"] = sl_price
                    meta["initial_risk"] = sl_distance
                self.log(
                    f"🔧 [啟動保護遷移] {symbol} 已重建紙上硬停損 SL={sl_price:.8g}",
                    "WARNING",
                )
                restored = True
        if restored:
            self.save_state()
        self.log("▶️ 紙上交易帳戶已啟動（純本地模擬，不連接真實交易所）")

    def load_state(self) -> None:
        if not os.path.exists(STATE_FILE):
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return
        self.balance = float(data.get("balance", INITIAL_BALANCE))
        self.realized_pnl = float(data.get("realized_pnl", 0.0))
        self.channel_profit_reentries = data.get("channel_profit_reentries", {})
        self.positions = data.get("positions", {})
        self.position_meta = data.get("position_meta", {})
        self.pending_limit_orders = data.get("pending_limit_orders", {})
        self.trades = data.get("trades", [])
        self.logs = data.get("logs", [])
        self.takeover_shadow_events = data.get("takeover_shadow_events", [])
        self.last_closed_at = {
            str(k): float(v) for k, v in data.get("last_closed_at", {}).items()
        }
        self.last_closed_side = {
            str(k): str(v) for k, v in data.get("last_closed_side", {}).items()
        }
        self.daily_date = data.get("daily_date")
        self.daily_start_balance = float(data.get("daily_start_balance", 0.0))
        self.daily_start_realized_pnl = float(data.get("daily_start_realized_pnl", 0.0))
        self.daily_halt_logged = bool(data.get("daily_halt_logged", False))
        self.pullback_outcome_stats = data.get("pullback_outcome_stats", {})
        self.entry_filter_stats = data.get("entry_filter_stats", {})
        self.entry_filter_last = data.get("entry_filter_last", {})
        self.breakout_qualification = data.get("breakout_qualification", {})
        self.pending_next_bar_wick = data.get("pending_next_bar_wick", {})
        self.last_consumed_breakout_signal_id = data.get("last_consumed_breakout_signal_id", {})
        self.failed_breakout_revalidation = data.get("failed_breakout_revalidation", {})
        self.d0_in_flight_state = data.get("d0_in_flight_state", {})
        for sym, infl in list(self.d0_in_flight_state.items()):
            self.d0_quarantine_state[sym] = True
        self.d0_consumed_state = data.get("d0_consumed_state", {})
        self.d0_failed_state = data.get("d0_failed_state", {})
        self.d0_quarantine_state.update(data.get("d0_quarantine_state", {}))
        self.shadow_parameter_stats = data.get("shadow_parameter_stats", {})
        self.shadow_parameter_last = data.get("shadow_parameter_last", {})
        self.manual_review = bool(data.get("manual_review", False))
        self.reconciliation_required = bool(data.get("reconciliation_required", False))
        self.manual_review_reason = str(data.get("manual_review_reason", "") or "")
        stored_accounting_version = int(data.get("accounting_version", 1))
        self.accounting_version = ACCOUNTING_VERSION
        if stored_accounting_version < ACCOUNTING_VERSION:
            recorded_open_fees = sum(
                float(trade.get("fee") or 0.0)
                for trade in self.trades
                if str(trade.get("action", "")).startswith("OPEN_")
            )
            remaining_open_fees = sum(
                float(pos.get("entry_price") or 0.0)
                * float(pos.get("qty") or 0.0)
                * TAKER_FEE_RATE
                for pos in self.positions.values()
            )
            missing_partial_refunds = sum(
                float(trade.get("amount") or 0.0) + float(trade.get("pnl") or 0.0)
                for trade in self.trades
                if str(trade.get("action", "")).startswith("PARTIAL_CLOSE_")
            )
            repair_amount = (
                max(0.0, recorded_open_fees - remaining_open_fees)
                + missing_partial_refunds
            )
            if repair_amount:
                self.balance += repair_amount
                if self.daily_start_balance > 0:
                    self.daily_start_balance += repair_amount
                self.logs.append({
                    "time": get_taipei_time_short(),
                    "timestamp": time.time(),
                    "text": (
                        "🔧 [紙上帳戶會計遷移] 已補回重複開倉費與分批平倉未入帳金額 "
                        f"{repair_amount:.4f} USDT"
                    ),
                    "level": "WARNING",
                })

        # ── 自動對帳修復：與持久化 PaperAccountTracker 同步，嚴防平倉未加回保證金導致餘額異常縮水 ──
        try:
            from core.models.paper_account_tracker import PaperAccountTracker
            tracker = PaperAccountTracker(auto_resume=True)
            if tracker.current_balance > 0:
                remaining_margins = sum(float(p.get("margin", 0.0)) for p in self.positions.values())
                expected_balance = max(0.0, float(tracker.current_balance) - remaining_margins)
                if abs(self.balance - expected_balance) > 0.1:
                    self.log(
                        f"🔧 [紙上帳戶餘額自癒] 偵測到帳戶餘額與交易記錄不一致 (原 {self.balance:.4f} USDT)，已自交易追蹤器修復為 {expected_balance:.4f} USDT (錢包總額 {tracker.current_balance:.4f} USDT)",
                        "WARNING",
                    )
                    self.balance = expected_balance
                    self.realized_pnl = float(tracker.current_balance - tracker.initial_balance)
                    if not self.positions:
                        self.available_balance = self.balance
                    self.save_state()
        except Exception:
            pass

        self.available_balance = self.get_available_balance()
        if stored_accounting_version < ACCOUNTING_VERSION:
            self.save_state()

    def save_state(self) -> None:
        data = {
            "balance": getattr(self, "balance", INITIAL_BALANCE),
            "realized_pnl": getattr(self, "realized_pnl", 0.0),
            "positions": getattr(self, "positions", {}),
            "position_meta": getattr(self, "position_meta", {}),
            "pending_limit_orders": getattr(self, "pending_limit_orders", {}),
            "trades": getattr(self, "trades", [])[:500],
            "logs": getattr(self, "logs", [])[-200:],
            "takeover_shadow_events": getattr(self, "takeover_shadow_events", [])[-2000:],
            "last_closed_at": getattr(self, "last_closed_at", {}),
            "last_closed_side": getattr(self, "last_closed_side", {}),
            "channel_profit_reentries": getattr(self, "channel_profit_reentries", {}),
            "daily_date": getattr(self, "daily_date", None),
            "daily_start_balance": getattr(self, "daily_start_balance", 0.0),
            "daily_start_realized_pnl": getattr(self, "daily_start_realized_pnl", 0.0),
            "daily_halt_logged": getattr(self, "daily_halt_logged", False),
            "pullback_outcome_stats": getattr(self, "pullback_outcome_stats", {}),
            "entry_filter_stats": getattr(self, "entry_filter_stats", {}),
            "entry_filter_last": getattr(self, "entry_filter_last", {}),
            "breakout_qualification": getattr(self, "breakout_qualification", {}),
            "pending_next_bar_wick": getattr(self, "pending_next_bar_wick", {}),
            "last_consumed_breakout_signal_id": getattr(self, "last_consumed_breakout_signal_id", {}),
            "failed_breakout_revalidation": getattr(self, "failed_breakout_revalidation", {}),
            "d0_in_flight_state": getattr(self, "d0_in_flight_state", {}),
            "d0_consumed_state": getattr(self, "d0_consumed_state", {}),
            "d0_failed_state": getattr(self, "d0_failed_state", {}),
            "d0_quarantine_state": getattr(self, "d0_quarantine_state", {}),
            "shadow_parameter_stats": getattr(self, "shadow_parameter_stats", {}),
            "shadow_parameter_last": getattr(self, "shadow_parameter_last", {}),
            "accounting_version": getattr(self, "accounting_version", ACCOUNTING_VERSION),
            "manual_review": bool(getattr(self, "manual_review", False)),
            "reconciliation_required": bool(getattr(self, "reconciliation_required", False)),
            "manual_review_reason": str(getattr(self, "manual_review_reason", "") or ""),
        }
        tmp_file = f"{STATE_FILE}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_file, STATE_FILE)
        except Exception:
            pass

    def reset_state(self) -> None:
        """清空所有帳戶狀態，重新從初始餘額開始，並刪除持久化的 state 檔案。"""
        self.balance = INITIAL_BALANCE
        self.available_balance = INITIAL_BALANCE
        self.realized_pnl = 0.0
        self.unrealized_pnl = 0.0
        self.positions = {}
        self.position_meta = {}
        self.pending_limit_orders = {}
        self.latest_prices = {}
        self.trades = []
        self.logs = []
        self.open_reject_reasons = {}
        self.closing_lock = set()
        self.last_closed_at = {}
        self.channel_profit_reentries = {}
        self.daily_date = None
        self.daily_start_balance = 0.0
        self.daily_start_realized_pnl = 0.0
        self.daily_halt_logged = False
        self.pullback_outcome_stats = {}
        self.entry_filter_stats = {}
        self.entry_filter_last = {}
        self.breakout_qualification = {}
        self.pending_next_bar_wick = {}
        self.last_consumed_breakout_signal_id = {}
        self.failed_breakout_revalidation = {}
        self.shadow_parameter_stats = {}
        self.shadow_parameter_last = {}
        self.takeover_shadow_events = []
        # 刪除持久化檔案，避免下次重啟時讀回舊資料
        try:
            if os.path.exists(STATE_FILE):
                os.remove(STATE_FILE)
        except Exception:
            pass
        self.log("🔄 [帳戶重置] 已清空所有交易記錄與損益，從初始餘額重新開始", "WARNING")

    def log(self, message: str, level: str = "INFO") -> None:
        if not hasattr(self, "logs") or not isinstance(getattr(self, "logs", None), list):
            self.logs = []
        # 視覺層過濾：將 'Mandatory_Fail: KEY(...)' 顯示成括號內的中文說明，或移除前綴並替換下劃線
        if isinstance(message, str) and "Mandatory_Fail:" in message:
            m = re.search(r"Mandatory_Fail:\s*[A-Za-z0-9_]+\(([^)]*)\)", message)
            if m:
                # 使用括號內文字（通常為中文說明）
                message = message.replace(m.group(0), m.group(1))
            else:
                # 未含括號時，僅移除前綴並把 KEY 裡的下劃線改成空格
                message = re.sub(r"Mandatory_Fail:\s*", "", message).replace("_", " ")

        self.logs.append({
            "time": get_taipei_time_short(),
            "timestamp": time.time(),
            "text": message,
            "level": level,
        })
        self.save_state()

    def record_qualification(self, symbol: str, qualification: dict) -> None:
        self.breakout_qualification[symbol] = qualification
        self.save_state()

    def consume_breakout_qualification(self, symbol: str, expected_signal_id: str) -> None:
        if expected_signal_id:
            self.last_consumed_breakout_signal_id[symbol] = expected_signal_id
            current = self.breakout_qualification.get(symbol)
            if current and current.get('pending_signal_id') == expected_signal_id:
                del self.breakout_qualification[symbol]
            self.save_state()

    def clear_qualification(self, symbol: str) -> None:
        if symbol in self.breakout_qualification:
            del self.breakout_qualification[symbol]
            self.save_state()

    def _check_daily_reset(self) -> None:
        today = get_taipei_now_str("%Y-%m-%d")
        if self.daily_date != today:
            self.daily_date = today
            self.daily_start_balance = self.balance
            self.daily_start_realized_pnl = self.realized_pnl
            self.daily_halt_logged = False

    def daily_loss_limit_hit(self) -> tuple:
        """回傳 (是否觸發熔斷, 今日虧損百分比)。跟 BinanceTestnetAccount
        同一套邏輯：觸發時只暫停開新倉，既有持倉的止損/止利不受影響。"""
        self._check_daily_reset()
        if self.daily_start_balance <= 0:
            return False, 0.0
        daily_pnl = self.realized_pnl - self.daily_start_realized_pnl
        loss_pct = max(0.0, -daily_pnl / self.daily_start_balance * 100.0)
        # 0 或負數代表測試時明確停用每日熔斷。
        hit = MAX_DAILY_LOSS_PCT > 0 and loss_pct >= MAX_DAILY_LOSS_PCT
        if hit and not self.daily_halt_logged:
            self.daily_halt_logged = True
            self.log(
                f"🛑 [每日熔斷] 今日已實現虧損 {loss_pct:.1f}%，達到門檻 "
                f"{MAX_DAILY_LOSS_PCT:.0f}%，暫停開新倉（既有持倉仍正常管理），"
                f"明日（台北時區）自動重置",
                "DANGER",
            )
        return hit, loss_pct

    def get_available_balance(self) -> float:
        # self.balance 已在開倉時扣除保證金；不可再扣一次持倉 margin。
        if self.balance < 5.0 and not self.positions:
            try:
                from core.models.paper_account_tracker import PaperAccountTracker
                tracker = PaperAccountTracker(auto_resume=True)
                if tracker.current_balance >= 5.0:
                    self.balance = float(tracker.current_balance)
                    self.realized_pnl = float(tracker.current_balance - tracker.initial_balance)
                    self.available_balance = self.balance
                    self.save_state()
            except Exception:
                pass
        return max(0.0, self.balance)

    def get_wallet_balance(self) -> float:
        # 錢包餘額 = 可用餘額 (self.balance) + 已使用保證金
        if self.balance < 5.0 and not self.positions:
            try:
                from core.models.paper_account_tracker import PaperAccountTracker
                tracker = PaperAccountTracker(auto_resume=True)
                if tracker.current_balance >= 5.0:
                    self.balance = float(tracker.current_balance)
                    self.realized_pnl = float(tracker.current_balance - tracker.initial_balance)
                    self.available_balance = self.balance
                    self.save_state()
            except Exception:
                pass
        return self.balance + sum(float(p.get("margin", 0.0)) for p in self.positions.values())

    async def open_position(
        self,
        symbol: str,
        side: str,
        price: float,
        amount_usdt: float,
        sl: float,
        tp: float,
        reason: str,
        atr: float = 0.0,
        leverage: int = None,
        signal_score: int = None,
        entry_context: dict = None,
        apply_slippage: bool = True,
    ) -> bool:
        """Serialize market entries per symbol and recheck account state."""
        from core.symbol_aliases import to_canonical_display_symbol

        lock_key = to_canonical_display_symbol(symbol)
        cross_locks = getattr(self, "_paper_cross_entry_locks", None)
        if not isinstance(cross_locks, dict):
            cross_locks = self._paper_cross_entry_locks = {}
        cross_lock = cross_locks.setdefault(lock_key, asyncio.Lock())
        locks = getattr(self, "_entry_open_locks", None)
        if not isinstance(locks, dict):
            locks = self._entry_open_locks = {}
        lock = locks.setdefault(symbol, asyncio.Lock())
        async with cross_lock:
            async with lock:
                from core.services.paper_entry_guard import paper_cross_ledger_entry_problem

                cross_problem = paper_cross_ledger_entry_problem(self, symbol)
                if cross_problem:
                    self.open_reject_reasons[symbol] = cross_problem
                    self.log(f"PAPER_CROSS_LEDGER_ENTRY_VETO {symbol} reason={cross_problem}", "WARNING")
                    return False
                external_position_check = getattr(
                    self, "entry_external_position_check", None,
                )
                if callable(external_position_check):
                    try:
                        if external_position_check(symbol):
                            self.open_reject_reasons[symbol] = "BLOCKED_DUPLICATE_ENTRY_EXTERNAL_PAPER_POSITION"
                            self.log(
                                f"ENTRY_GATE {symbol} BLOCKED_DUPLICATE_ENTRY_EXTERNAL_PAPER_POSITION",
                                "WARNING",
                            )
                            return False
                    except Exception as exc:
                        self.open_reject_reasons[symbol] = "BLOCKED_EXTERNAL_PAPER_POSITION_CHECK_FAILED"
                        self.log(
                            f"ENTRY_GATE {symbol} BLOCKED_EXTERNAL_PAPER_POSITION_CHECK_FAILED: {exc}",
                            "ERROR",
                        )
                        return False
                progress = getattr(self, "_paper_entry_in_progress", None)
                if not isinstance(progress, set):
                    progress = self._paper_entry_in_progress = set()
                progress.add(lock_key)
                try:
                    opened = await self._open_position_unlocked(
                        symbol, side, price, amount_usdt, sl, tp, reason, atr,
                        leverage, signal_score, entry_context, apply_slippage,
                    )
                except asyncio.CancelledError:
                    self.log(
                        f"PAPER_ENTRY_OUTCOME_UNKNOWN {symbol} reason=TASK_CANCELLED",
                        "WARNING",
                    )
                    raise
                except Exception:
                    # Preserve the reservation after an unknown submission outcome.
                    raise
                progress.discard(lock_key)
                return opened

    async def _open_position_unlocked(
        self,
        symbol: str,
        side: str,
        price: float,
        amount_usdt: float,
        sl: float,
        tp: float,
        reason: str,
        atr: float = 0.0,
        leverage: int = None,
        signal_score: int = None,
        entry_context: dict = None,
        apply_slippage: bool = True,
    ) -> bool:
        from core.config import ENTRY_SUBMISSION_ENABLED, TRADING_ENABLED, DRY_RUN, CLOSE_ONLY_MODE
        if not isinstance(getattr(self, "open_reject_reasons", None), dict):
            self.open_reject_reasons = {}
        self.open_reject_reasons.pop(symbol, None)
        if not TRADING_ENABLED and not DRY_RUN:
            reason_code = "BLOCKED_TRADING_DISABLED"
            self.open_reject_reasons[symbol] = reason_code
            self.log(f"🛡️ [TRADING_DISABLED] 阻斷開倉: {symbol} {side} (目前為純觀測模式)", "WARNING")
            return False
        if CLOSE_ONLY_MODE:
            reason_code = "BLOCKED_CLOSE_ONLY_MODE"
            self.open_reject_reasons[symbol] = reason_code
            self.log(f"🛡️ [CLOSE_ONLY_MODE] 阻斷開倉: {symbol} {side} (只准平倉)", "WARNING")
            return False
        if not ENTRY_SUBMISSION_ENABLED:
            reason_code = "BLOCKED_ENTRY_SUBMISSION_DISABLED"
            self.open_reject_reasons[symbol] = reason_code
            self.log(
                f"ENTRY_GATE {symbol} {reason_code}",
                "WARNING",
            )
            return False
        if symbol in self.closing_lock:
            reason_code = "BLOCKED_ENTRY_CLOSE_IN_PROGRESS"
            self.open_reject_reasons[symbol] = reason_code
            self.log(f"ENTRY_GATE {symbol} {reason_code}", "WARNING")
            return False
        if symbol in self.pending_limit_orders:
            reason_code = "BLOCKED_ENTRY_PENDING_LIMIT_ORDER"
            self.open_reject_reasons[symbol] = reason_code
            self.log(f"ENTRY_GATE {symbol} {reason_code}", "WARNING")
            return False

        import time
        from core.gates.central_entry_gate import CentralEntryGate
        from core.services.order_audit_trail import OrderAuditTrail

        entry_context = dict(entry_context or {})
        entry_context.setdefault("account_balance", float(self.get_wallet_balance()))
        if symbol not in self.positions:
            from core.services.post_exit_reentry_guard import (
                same_1m_exit_lock_problem,
            )
            exit_bar_problem = same_1m_exit_lock_problem(
                self, symbol, now_ms=int(time.time() * 1000),
            )
            if exit_bar_problem:
                self.open_reject_reasons[symbol] = exit_bar_problem
                self.log(
                    f"ENTRY_GATE {symbol} {exit_bar_problem}",
                    "WARNING",
                )
                return False
        signal_id = entry_context.get("signal_id") or CentralEntryGate.generate_signal_id(symbol, side, str(reason or "OPEN"))
        entry_context["signal_id"] = signal_id
        entry_method_authority = entry_context.get("entry_method_authority")
        if entry_method_authority:
            from core.services.entry_methods import revalidate_entry_method

            method_frame = next(
                (
                    entry_context.get(key)
                    for key in ("entry_gate_frame", "frame", "raw_df")
                    if entry_context.get(key) is not None
                ),
                None,
            )
            if method_frame is None:
                self.log(
                    f"ENTRY_METHOD_ACCOUNT_VETO {symbol} BLOCKED_ENTRY_METHOD_FRAME_UNAVAILABLE",
                    "WARNING",
                )
                return False
            method_allowed, method_reason = revalidate_entry_method(
                method_frame,
                symbol=symbol,
                side=side,
                quote=price,
                context=entry_context,
            )
            if not method_allowed:
                self.log(
                    f"ENTRY_METHOD_ACCOUNT_VETO {symbol} {method_reason}",
                    "WARNING",
                )
                return False
            entry_context["_entry_method_validated"] = True
            entry_context["entry_gate_quote"] = float(price)
        # Pivot/priority-channel entries arrive without a quote; the meme firewall needs the order price.
        if entry_context.get("entry_gate_quote") is None and price is not None:
            entry_context["entry_gate_quote"] = float(price)

        # ──【全鏈路審計階段 1：訊號產生】──
        OrderAuditTrail.record_signal_generated(
            symbol=symbol,
            side=side,
            price=price,
            source=str(entry_context.get("source") or reason or "STRATEGY"),
            bar_timestamp=float(entry_context.get("channel_confirmation_bar_id") or entry_context.get("bar_timestamp") or time.time()),
            signal_id=signal_id,
            account=self,
        )

        # ──【基礎帳戶狀態硬攔截：持倉、平倉鎖、待成交掛單】──
        if symbol in self.positions:
            self.log(f"🛑 [CENTRAL_GATE_BLOCK] {symbol} 已有持倉，拒絕重複開倉 | signal_id={signal_id}", "WARNING")
            return False
        if symbol in getattr(self, "closing_lock", set()):
            self.log(f"🛑 [CENTRAL_GATE_BLOCK] {symbol} 處於平倉鎖定中，拒絕開倉 | signal_id={signal_id}", "WARNING")
            return False
        if symbol in getattr(self, "pending_limit_orders", {}):
            self.log(f"🛑 [CENTRAL_GATE_BLOCK] {symbol} 已有待成交掛單，拒絕重複開倉 | signal_id={signal_id}", "WARNING")
            return False

        # ──【全鏈路審計階段 2：中央 EntryGate 硬性條件審查】──
        eval_frame = entry_context.get("frame")
        if eval_frame is None:
            eval_frame = entry_context.get("entry_gate_frame")
        if eval_frame is None:
            eval_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)
        if eval_frame is None and hasattr(self, "entry_frame_provider"):
            provider = getattr(self, "entry_frame_provider", None)
            if callable(provider):
                try:
                    eval_frame = provider(symbol)
                except Exception:
                    eval_frame = None

        lobster_meta = entry_context.get("meta")
        lobster_meta = lobster_meta if isinstance(lobster_meta, dict) else {}
        entry_authority = (
            entry_context.get("entry_authority")
            or lobster_meta.get("entry_authority")
        )
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        is_lobster_policy_active = lobster_5m_policy_enabled(symbol)
        is_authority_entry = entry_authority in {
            "WAIT", "KC2BAR",
        } or (
            is_lobster_policy_active
            and entry_authority == "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
        )
        is_ui_force_manual = bool(
            entry_context.get("manual_entry") in (True, "true", "TRUE")
            or entry_context.get("is_manual") in (True, "true", "TRUE")
            or str(entry_context.get("source") or "").upper() == "MANUAL"
            or str(reason or "").upper().startswith("手動開倉")
            or str(reason or "").upper() == "MANUAL"
        )
        is_lobster_authority_entry = (
            is_lobster_policy_active
            and entry_authority == "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
            and not is_ui_force_manual
        )
        if not is_ui_force_manual and not is_authority_entry:
            from core.services.paper_entry_guard import paper_entry_precondition

            chop_allowed, chop_reason = paper_entry_precondition(eval_frame)
            if not chop_allowed:
                self.open_reject_reasons[symbol] = chop_reason
                self.log(
                    f"PAPER_ENTRY_CHOP_VETO {symbol} side={side} reason={chop_reason}",
                    "WARNING",
                )
                return False
            from core.services.paper_dual_trend_policy import paper_entry_problem

            trend_problem = paper_entry_problem(eval_frame, side)
            if trend_problem:
                self.open_reject_reasons[symbol] = trend_problem
                self.log(
                    f"PAPER_DUAL_TREND_ENTRY_VETO {symbol} side={side} reason={trend_problem}",
                    "WARNING",
                )
                return False
            if str(getattr(side, "value", side) or "").upper() == "SHORT":
                from core.services.paper_entry_guard import paper_short_entry_problem

                short_problem = paper_short_entry_problem(eval_frame, price, reason)
                if short_problem:
                    self.open_reject_reasons[symbol] = short_problem
                    self.log(
                        f"PAPER_SHORT_ENTRY_VETO {symbol} reason={short_problem}",
                        "WARNING",
                    )
                    return False
        if not is_ui_force_manual and not is_authority_entry:
            from core.services.post_exit_reentry_guard import post_exit_reentry_problem
            post_exit_problem = post_exit_reentry_problem(
                self, symbol, side, eval_frame, float(price or 0.0),
            )
            if post_exit_problem:
                self.log(
                    f"POST_EXIT_ENTRY_VETO {symbol} side={side} reason={post_exit_problem}",
                    "WARNING",
                )
                return False
        if not is_ui_force_manual and not is_authority_entry:

            if eval_frame is not None:
                if isinstance(eval_frame, pd.DataFrame):
                    from core.services.low_latency_exit import wrap_frame_ref as _wrap_frame_ref
                    for k in ("direction_override", "intrabar_authorized", "is_agile_trigger", "is_cross_mid", "entry_type", "strategy_mode", "allow_kc_internal", "is_v_shape_recovery", "is_v_shape_breakdown", "is_peak_valley_inflection", "is_pv_flip", "pv_flip_bar_id", "pv_flip_origin_exit_reason", "pv_flip_watch_state", "frame_5m"):
                        if k in entry_context:
                            eval_frame.attrs[k] = _wrap_frame_ref(entry_context[k]) if k == "frame_5m" else entry_context[k]

                is_mtf_validated = (
                    entry_context.get("entry_method_authority") == "MTF_KC_STATE_MACHINE"
                    and bool(entry_context.get("_entry_method_validated"))
                )
                # ──【方向總開關物理硬核驗 (Direction Master Lock)】──
                from core.gates.direction_master_lock import extract_direction_metrics_from_frame
                dir_metrics = None if is_mtf_validated else extract_direction_metrics_from_frame(eval_frame)
                if dir_metrics:
                    m5_c = dir_metrics["ma5_curr"]
                    m5_p = dir_metrics["ma5_prev"]
                    kc_m = dir_metrics["kc_middle"]
                    kc_m_p = dir_metrics.get("kc_middle_prev")
                    side_up = side.upper()
                    is_override = bool(
                        entry_context.get("direction_override")
                        or entry_context.get("is_swing_pivot")
                        or entry_context.get("_entry_method_validated")
                    )
                    is_mtf_entry = (
                        entry_context.get("entry_method_authority")
                        == "MTF_KC_STATE_MACHINE"
                    )

                    # 🛑 規則：KC 通道中軌斜率一票否決 (物理硬阻斷；已驗證之雙向峰谷轉向與條件式反手例外放行)
                    pv_override = bool(entry_context.get("is_peak_valley_inflection"))
                    pv_flip_verified = False
                    if entry_context.get("is_pv_flip"):
                        from core.services.low_latency_exit import verify_pv_flip_entry_authority
                        pv_flip_verified = verify_pv_flip_entry_authority(
                            eval_frame, side=side_up, live_price=price, context=entry_context, symbol=symbol,
                        )
                    if (
                        kc_m_p is not None
                        and math.isfinite(kc_m_p)
                        and not pv_override
                        and not pv_flip_verified
                        and entry_context.get("manual_entry") is not True
                    ):
                        if (
                            (not entry_context.get("_entry_method_validated") or is_mtf_entry)
                            and side_up == "SHORT" and kc_m >= kc_m_p
                        ):
                            err_msg = f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} KC 通道中軌斜率走平或向上 (kc_mid={kc_m:.6f} >= prev={kc_m_p:.6f})，未明確向下 100% 嚴禁開空！"
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False
                        elif (
                            (not entry_context.get("_entry_method_validated") or is_mtf_entry)
                            and side_up == "LONG" and kc_m <= kc_m_p
                        ):
                            err_msg = f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} KC 通道中軌斜率走平或向下 (kc_mid={kc_m:.6f} <= prev={kc_m_p:.6f})，未明確向上 100% 嚴禁開多！"
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False

                    if pv_flip_verified:
                        pass  # 已通過條件式反手獨立數學複驗（含 KC 極值反轉提前拐頭情境）
                    elif is_override:
                        # 特例轉折放行：豁免中軌位置，但 MA5 斜率必須嚴格同向拐頭
                        if side_up == "SHORT" and m5_c >= m5_p:
                            err_msg = f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} 轉折開空但 MA5 未向下拐頭 (ma5_curr={m5_c:.6f} >= ma5_prev={m5_p:.6f})，強制攔截！"
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False
                        elif side_up == "LONG" and m5_c <= m5_p:
                            err_msg = f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} 轉折開多但 MA5 未向上拐頭 (ma5_curr={m5_c:.6f} <= ma5_prev={m5_p:.6f})，強制攔截！"
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False
                    else:
                        # 常規開倉：嚴格執行中軌位置與斜率方向限制
                        if side_up == "SHORT" and (m5_c > kc_m or m5_c > m5_p):
                            err_msg = (
                                f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} MA5 在中軌上方 (ma5={m5_c:.6f} > kc_mid={kc_m:.6f}) "
                                f"或斜率向上 (ma5_curr={m5_c:.6f} > ma5_prev={m5_p:.6f})，嚴禁逆勢開空！"
                            )
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False
                        elif side_up == "LONG" and (m5_c < kc_m or m5_c < m5_p):
                            err_msg = (
                                f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} MA5 在中軌下方 (ma5={m5_c:.6f} < kc_mid={kc_m:.6f}) "
                                f"或斜率向下 (ma5_curr={m5_c:.6f} < ma5_prev={m5_p:.6f})，嚴禁逆勢開多！"
                            )
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False

                if isinstance(eval_frame, pd.DataFrame):
                    from core.services.low_latency_exit import wrap_frame_ref as _wrap_frame_ref
                    for k in ("direction_override", "is_agile_trigger", "is_cross_mid", "entry_type", "strategy_mode", "allow_kc_internal", "is_v_shape_recovery", "is_v_shape_breakdown", "is_peak_valley_inflection", "is_pv_flip", "pv_flip_bar_id", "pv_flip_origin_exit_reason", "pv_flip_watch_state", "frame_5m"):
                        if k in entry_context:
                            eval_frame.attrs[k] = _wrap_frame_ref(entry_context[k]) if k == "frame_5m" else entry_context[k]

                    # 微觀動能突破 (Momentum Override) 豁免機制
                    try:
                        last_k = eval_frame.iloc[-1]
                        prev_k = eval_frame.iloc[-2] if len(eval_frame) >= 2 else last_k
                        c_atr = float(last_k.get("atr", 0.0) or (float(last_k["close"]) * 0.01))
                        c_mid = float(last_k.get("kc_middle", last_k["close"]))
                        m5_c = float(last_k.get("ma5", last_k["close"]))
                        m5_p = float(prev_k.get("ma5", m5_c))
                        is_v_recovery = bool(
                            float(last_k["close"]) > c_mid
                            and m5_c > m5_p
                            and float(last_k["close"]) > float(last_k["open"])
                            and (float(last_k["close"]) - float(last_k["open"])) >= 0.4 * c_atr
                        )
                        is_v_breakdown = bool(
                            float(last_k["close"]) < c_mid
                            and m5_c < m5_p
                            and float(last_k["close"]) < float(last_k["open"])
                            and (float(last_k["open"]) - float(last_k["close"])) >= 0.4 * c_atr
                        )
                        if (side == "LONG" and is_v_recovery) or (side == "SHORT" and is_v_breakdown):
                            eval_frame.attrs["is_v_shape_recovery"] = is_v_recovery
                            eval_frame.attrs["is_v_shape_breakdown"] = is_v_breakdown
                    except Exception:
                        pass
                src_str = str(entry_context.get("source") or reason or "").upper()
                sig_str = str(entry_context.get("candidate_signal_type") or entry_context.get("entry_type") or "").upper()
                is_bar_forming = False
                if isinstance(eval_frame, pd.DataFrame) and len(eval_frame) > 0:
                    is_bar_forming = not bool(eval_frame.iloc[-1].get("is_closed", True))

                gate_res = CentralEntryGate.verify_and_authorize(
                    symbol=symbol,
                    side=side,
                    price=price,
                    klines_or_snapshot=eval_frame,
                    signal_id=signal_id,
                    source=f"{src_str}|{sig_str}",
                    allow_intrabar=bool(
                        is_bar_forming
                        and (
                            entry_context.get("intrabar_authorized") is True
                            or (
                                entry_context.get("upstream_entry_gate_authorized") is True
                                and "UNIFIED_PIPELINE" in src_str
                            )
                            or entry_context.get("direction_override") is True
                        )
                    ),
                )
                OrderAuditTrail.record_entry_gate_eval(
                    symbol=symbol,
                    side=side,
                    signal_id=signal_id,
                    gate_result=gate_res,
                    account=self,
                )
                if not gate_res.passed:
                    self.log(
                        f"🛑 [CENTRAL_ENTRY_GATE_VETO] {symbol} {side} 拒絕開倉: {gate_res.reason} | signal_id={signal_id}",
                        "WARNING",
                    )
                    return False
                entry_context["_central_gate_passed"] = True
        else:
            entry_context["_central_gate_passed"] = True
            self.log(
                f"⚡ [MANUAL_ORDER] {symbol} {side} 手動開倉指令，直接放行中央策略門禁審查 | signal_id={signal_id}",
                "INFO",
            )

        is_manual_request = (
            entry_context.get("is_manual") in [True, "true", "TRUE"]
            or entry_context.get("manual_entry") in [True, "true", "TRUE"]
            or entry_context.get("source") == "MANUAL"
            or reason == "MANUAL"
        )
        if is_manual_request and eval_frame is None:
            self.log(
                f"ENTRY_MATH_GATE {symbol} BLOCKED_INSUFFICIENT_DATA",
                "WARNING",
            )
            raise ValueError("BLOCKED_INSUFFICIENT_DATA")
        if not is_manual_request:
            provider = getattr(self, "entry_frame_provider", None)
            if callable(provider) and entry_context.get("entry_gate_frame") is None:
                import asyncio
                import time
                started = time.monotonic()
                self.log(f"ENTRY_FINAL_SNAPSHOT_START symbol={symbol}", "INFO")
                try:
                    try:
                        snapshot_request = provider(
                            symbol,
                            timeframe_ms=int(
                                entry_context.get("entry_timeframe_ms") or 60_000
                            ),
                        )
                    except TypeError:
                        snapshot_request = provider(symbol)
                    entry_context["entry_gate_frame"] = await asyncio.wait_for(
                        snapshot_request, timeout=18.0,
                    )
                except asyncio.TimeoutError:
                    self.log(
                        f"ENTRY_FINAL_SNAPSHOT_TIMEOUT symbol={symbol} timeout_seconds=18",
                        "WARNING",
                    )
                    return False
                elapsed = time.monotonic() - started
                snapshot = entry_context["entry_gate_frame"]
                verified = bool(
                    snapshot is not None
                    and getattr(snapshot, "attrs", {}).get("entry_finality_verified")
                )
                self.log(
                    f"ENTRY_FINAL_SNAPSHOT_RESULT symbol={symbol} verified={verified} "
                    f"elapsed_seconds={elapsed:.2f}",
                    "INFO" if verified else "WARNING",
                )
                if not verified:
                    return False
        is_manual = (
            entry_context.get('is_manual') in [True, 'true', 'TRUE']
            or entry_context.get('manual_entry') in [True, 'true', 'TRUE']
            or entry_context.get('source') == 'MANUAL'
            or reason == 'MANUAL'
        )
        is_wild_swing = (
            str(entry_context.get('entry_mode') or '').upper() == 'WILD_SWING'
            and entry_context.get('source') == 'WILD_SWING_1M'
        )
        if is_manual and not is_wild_swing:
            # A manual fill is still managed under the bot's normal position
            # lifecycle. Normalize here so alternate API callers cannot create
            # an unmanaged/legacy-mode position by omitting these fields.
            entry_context.update({
                'entry_mode': 'CHANNEL_SWING',
                'manual_entry': True,
                'managed_by_bot': True,
            })
        elif is_wild_swing:
            entry_context['managed_by_bot'] = True

        from core.services.math_execution_gate import validate_entry_at_execution
        math_allowed, math_reason = await validate_entry_at_execution(
            self, symbol, side, entry_context, execution_price=price,
        )
        if not math_allowed:
            message = f"[FORBIDDEN_ENTRY] {math_reason}"
            self.log(f"ENTRY_MATH_GATE {symbol} {message}", "WARNING")
            from core.services.execution_manager import ExecutionManager
            ExecutionManager._last_open_error[symbol] = str(math_reason)
            return False

        if (
            not is_manual
            and not is_authority_entry
            and 'snapshot' in entry_context
        ):
            snapshot = entry_context['snapshot']
            if 'candles' in snapshot and len(snapshot['candles']) > 0:
                current_bar = snapshot['candles'][-1]
                c_close = current_bar['close']
                kc_upper = current_bar['kc_upper']
                kc_lower = current_bar['kc_lower']
                kc_middle = current_bar.get('kc_middle', (kc_upper + kc_lower) / 2)
                code = entry_context.get('entry_signal_code')
                climax_flip = (
                    code == 'CLIMAX_REVERSAL_FLIP'
                    and entry_context.get('entry_phase') == 'EXTREME_CLIMAX_FLIP'
                )
                top_waterfall_flip = code in (
                    'AUTHORIZED_BY_TOP_WATERFALL_FLIP_SHORT', 'TOP_WATERFALL_FLIP',
                ) and entry_context.get('entry_phase') == 'KC_TOP_WATERFALL_FLIP'
                direction_override = bool(
                    (entry_context and (
                        entry_context.get('direction_override')
                        or entry_context.get('allow_kc_internal')
                        or entry_context.get('is_cross_mid')
                        or entry_context.get('strategy_mode') == 'AGILE_MOMENTUM'
                        or entry_context.get('entry_type') == 'SWING_PIVOT'
                        or entry_context.get('entry_type') == 'CROSS_MID'
                    ))
                    or climax_flip or top_waterfall_flip or code in (
                        'AUTHORIZED_BY_MIDLINE_BREAK_SHORT',
                        'AUTHORIZED_BY_MIDLINE_BREAK_LONG',
                        'KC_GOLDEN_CROSS_FAST_LONG',
                        'KC_DEATH_CROSS_FAST_SHORT',
                        'KC_MOMENTUM_BURST_LONG',
                        'KC_MOMENTUM_BURST_SHORT',
                        'AUTHORIZED_SHADOW_RETEST_ENTRY',
                        'AUTHORIZED_BY_TREND_CONTINUATION_LONG',
                        'AUTHORIZED_BY_TREND_CONTINUATION_SHORT',
                        'TRIGGER_C_CONTINUATION',
                        'AUTHORIZED_BY_VALLEY_REVERSAL_FLIP_LONG',
                        'AUTHORIZED_BY_PEAK_FLIP_SHORT',
                        'AUTHORIZED_BY_PEAK_REVERSAL_FLIP_SHORT',
                        'AUTHORIZED_TOP_REVERSAL_SHORT',
                        'MA_CROSSOVER',
                        'ENTRY_LONG_EMA_CROSS_MID',
                        'ENTRY_SHORT_EMA_CROSS_MID',
                    )
                    or any(k in str(reason).upper() for k in ('CROSS_MID', 'EMA_CROSS', 'MA_CROSS', 'AGILE'))
                )
                swing_pivot_override = bool(
                    direction_override
                    and (
                        entry_context.get('is_peak_valley_inflection')
                        or 'PIVOT' in str(entry_context.get('entry_type') or '').upper()
                        or 'INFLECTION' in str(entry_context.get('entry_type') or '').upper()
                        or 'FLIP' in str(entry_context.get('entry_type') or '').upper()
                        or 'CROSS' in str(entry_context.get('entry_type') or '').upper()
                        or 'SWING' in str(entry_context.get('entry_type') or '').upper()
                        or any(k in str(reason).upper() for k in ('PIVOT', 'INFLECTION', 'FLIP', 'CROSS', 'SWING'))
                        or any(k in str(entry_context.get('candidate_signal_type') or '').upper() for k in ('PIVOT', 'INFLECTION', 'FLIP', 'CROSS', 'SWING'))
                    )
                )
                # ━━━━━━━ 全幣種物理硬防線：不可繞過 ━━━━━━━
                # 1. 通道外軌突破限制（若為均線金叉/死叉敏捷轉折單，豁免破軌限制，允許通道內提早佈局）
                if not direction_override and side == 'LONG' and price <= kc_upper:
                    self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] 場內未破上軌強制拒單！執行價({price}) <= 上軌({kc_upper})", 'CRITICAL')
                    raise RuntimeError(f"嚴禁通道內開多！執行價({price}) <= 上軌({kc_upper})")
                if not direction_override and side == 'SHORT' and price >= kc_lower:
                    self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] 場內未破下軌強制拒單！執行價({price}) >= 下軌({kc_lower})", 'CRITICAL')
                    raise RuntimeError(f"嚴禁通道內開空！執行價({price}) >= 下軌({kc_lower})")

                # 2. 中軌正向側底線安全防線（金叉做多必須在 KC 中軌上方，死叉做空必須在 KC 中軌下方）
                if side == 'LONG' and price < kc_middle and not swing_pivot_override:
                    self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] 中軌下方嚴禁開多！執行價({price}) < 中軌({kc_middle})", 'CRITICAL')
                    raise RuntimeError(f"中軌下方嚴禁開多！執行價({price}) < 中軌({kc_middle})")
                if side == 'SHORT' and price > kc_middle and not swing_pivot_override:
                    self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] 中軌上方嚴禁開空！執行價({price}) > 中軌({kc_middle})", 'CRITICAL')
                    raise RuntimeError(f"中軌上方嚴禁開空！執行價({price}) > 中軌({kc_middle})")

                # 2.5 🟢/🔴 MA5 斜率、慢線相對位置與 K 棒顏色絕對硬核防線（絕不可繞過）
                ma5_val = float(current_bar.get("ma5", current_bar.get("close", price)))
                ma15_val = float(current_bar.get("ma15", current_bar.get("kc_middle", kc_middle)))
                prev_bar_m3 = float(snapshot["candles"][-2].get("ma5", ma5_val)) if len(snapshot["candles"]) >= 2 else ma5_val
                bar_c = float(current_bar.get("close", price))
                bar_o = float(current_bar.get("open", price))

                if side == "LONG":
                    if ma5_val <= prev_bar_m3:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 當前未向上(ma5={ma5_val} <= prev={prev_bar_m3})，嚴禁開多！", 'CRITICAL')
                        raise RuntimeError(f"MA5 未向上，嚴禁開多！ma5={ma5_val} <= prev={prev_bar_m3}")
                    if ma5_val < ma15_val and ma5_val < kc_middle and not swing_pivot_override:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 位於慢線與中軌下方(ma5={ma5_val} < ma15={ma15_val}, kc_mid={kc_middle})，嚴禁開多！", 'CRITICAL')
                        raise RuntimeError(f"MA5 位於慢線下方，嚴禁開多！ma5={ma5_val} < ma15={ma15_val}")
                    if bar_c <= bar_o:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] 當前 K 棒非實體陽線(close={bar_c} <= open={bar_o})，嚴禁開多！", 'CRITICAL')
                        raise RuntimeError(f"當前 K 棒非實體陽線，嚴禁開多！close={bar_c} <= open={bar_o}")
                elif side == "SHORT":
                    if ma5_val >= prev_bar_m3:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 當前未向下(ma5={ma5_val} >= prev={prev_bar_m3})，嚴禁開空！", 'CRITICAL')
                        raise RuntimeError(f"MA5 未向下，嚴禁開空！ma5={ma5_val} >= prev={prev_bar_m3}")
                    if ma5_val > ma15_val and ma5_val > kc_middle and not swing_pivot_override:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 位於慢線與中軌上方(ma5={ma5_val} > ma15={ma15_val}, kc_mid={kc_middle})，嚴禁開空！", 'CRITICAL')
                        raise RuntimeError(f"MA5 位於慢線上方，嚴禁開空！ma5={ma5_val} > ma15={ma15_val}")
                    if bar_c >= bar_o:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] 當前 K 棒非實體陰線(close={bar_c} >= open={bar_o})，嚴禁開空！", 'CRITICAL')
                        raise RuntimeError(f"當前 K 棒非實體陰線，嚴禁開空！close={bar_c} >= open={bar_o}")

                # 3. 大週期 CK 趨勢防線（敏捷動能轉折單豁免跨週期鎖定，交由當前週期結構性止損保護）
                if not direction_override and len(snapshot['candles']) >= 2:
                    prev_bar = snapshot['candles'][-2]
                    ck_up = (current_bar['kc_middle'] > prev_bar['kc_middle']
                             and current_bar['kc_upper'] >= prev_bar['kc_upper'])
                    if side == 'SHORT' and ck_up:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] ↑CK 向上趨勢，嚴禁逆勢開空！", 'CRITICAL')
                        raise RuntimeError("大週期向上嚴禁開空！")
                    ck_down = (current_bar['kc_middle'] < prev_bar['kc_middle']
                               and current_bar['kc_lower'] <= prev_bar['kc_lower'])
                    if side == 'LONG' and ck_down:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] ↓CK 向下趨勢，嚴禁逆勢開多！", 'CRITICAL')
                        raise RuntimeError("大週期向下嚴禁開多！")


        if is_manual:
            from core.services.entry_firewall import require_ma5_ma15_entry_gates

            gate_frame = entry_context.get("entry_gate_frame")
            if gate_frame is None:
                provider = getattr(self, "entry_frame_provider", None)
                if callable(provider):
                    try:
                        gate_frame = provider(symbol)
                        if hasattr(gate_frame, "__await__"):
                            gate_frame = await gate_frame
                        if gate_frame is not None:
                            entry_context["entry_gate_frame"] = gate_frame
                    except Exception:
                        gate_frame = None

            if (
                entry_context.get("entry_method_authority") != "MTF_KC_STATE_MACHINE"
                and entry_context.get("manual_entry") is not True
            ):
                require_ma5_ma15_entry_gates(
                    entry_context.get("entry_gate_frame"),
                    side,
                    quote=entry_context.get("entry_gate_quote", price),
                    is_manual=True,
                )
            # Manual orders skip strategy-signal validation but still require
            # the hard MA entry gates and the normal account safety checks.
            entry_decision = {}
        from core.services.entry_methods import (
            KC_EARLY_MIDLINE_BREAK,
            KC_DUAL_TREND_LOCATION,
            KC_MIDLINE_MOMENTUM,
            KC_SINGLE_BAR_BREAKOUT,
            KC_TWO_BAR_BREAKOUT,
            MTF_KC_STATE_MACHINE,
        )
        from core.symbol_aliases import is_meme_breakout_symbol
        strategy_meme_entry = is_meme_breakout_symbol(symbol) and (
            "UNIFIED_PIPELINE" in str(entry_context.get("source") or "")
            or bool(entry_context.get("entry_method_authority"))
        )
        if not is_manual or strategy_meme_entry or entry_context.get("entry_method_authority") in (
            KC_EARLY_MIDLINE_BREAK, KC_TWO_BAR_BREAKOUT,
            KC_SINGLE_BAR_BREAKOUT, KC_MIDLINE_MOMENTUM,
            KC_DUAL_TREND_LOCATION,
        ):
            from core.services.entry_firewall import validate_account_entry
            try:
                entry_decision = await validate_account_entry(self, symbol, side, entry_context)
            except ValueError as exc:
                if not str(exc).startswith("[FORBIDDEN_ENTRY]"):
                    raise
                self.open_reject_reasons[symbol] = str(exc)
                self.log(f"PAPER_ENTRY_REJECTED_BEFORE_SUBMIT {symbol} reason={exc}", "WARNING")
                return False
            if (
                entry_context.get("entry_authority") in {"WAIT", "KC2BAR"}
                or entry_context.get("entry_method_authority") == MTF_KC_STATE_MACHINE
            ):
                price = float(entry_decision["price"])
                if entry_decision.get("entry_atr") is not None:
                    atr = float(entry_decision["entry_atr"])
        from core.services.entry_contract import enforce_final_order_wick_gate
        if not is_lobster_authority_entry:
            await enforce_final_order_wick_gate(
                self, symbol, side, entry_context=entry_context,
            )
        structural_stop = entry_decision.get('initial_sl')
        
        # The shared account firewall above owns strategy validation. Repeating
        # a different strategy here caused runtime crashes and conflicting gates.

        entry_payload = dict(entry_context or {})
        entry_mode = str(entry_payload.get("entry_mode") or "").upper()
        dca_stage = entry_payload.get("dca_stage")
        explicit_dca_top_up = bool(
            ENABLE_DCA_LIMIT
            and isinstance(dca_stage, (int, float))
            and int(dca_stage) >= 2
        )
        is_top_up = symbol in self.positions
        if is_top_up:
            if self.positions[symbol]["side"] != side:
                self.log(f"🛑 {symbol} 已有反向倉位，拒絕加碼", "WARNING")
                return False
            held_mode = str(
                self.positions[symbol].get("entry_mode")
                or self.position_meta.get(symbol, {}).get("entry_mode")
                or ""
            ).upper()
            if entry_mode in ("CHANNEL_SWING", "WILD_SWING") or held_mode in ("CHANNEL_SWING", "WILD_SWING"):
                self.log(f"🛑 {symbol} 策略持倉中，拒絕加碼", "WARNING")
                return False
            if not explicit_dca_top_up:
                self.log(f"🛑 {symbol} 已有同向持倉，非 DCA 加碼一律拒絕", "WARNING")
                return False
        if signal_score is not None and signal_score < MIN_OPEN_SIGNAL_SCORE:
            self.log(f"🛑 {symbol} 訊號分數 {signal_score} 低於 {MIN_OPEN_SIGNAL_SCORE} 分下限，拒絕開倉", "WARNING")
            return False
        if amount_usdt <= 0:
            self.log(f"🛑 {symbol} 下單金額為 0，拒絕開倉", "WARNING")
            return False

        if self.d0_quarantine_state.get(symbol):
            self.log(f"🛑 [D0_QUARANTINE_BLOCKED] {symbol} is quarantined. Order blocked.", "WARNING")
            return False

        is_d0 = entry_context and entry_context.get("entry_phase") == "D0_STRUCTURE_BREAK"
        d0_event_id = entry_context.get("d0_event_id") if entry_context else None

        if is_d0:
            if self.d0_consumed_state.get(symbol) == d0_event_id:
                return False
            if self.d0_failed_state.get(symbol) == d0_event_id:
                return False

        import uuid, time
        client_order_id = f"AGY_D0_{uuid.uuid4().hex[:16]}" if is_d0 else None

        if is_d0:
            self.d0_in_flight_state[symbol] = {
                "d0_event_id": d0_event_id,
                "client_order_id": client_order_id,
                "side": side,
                "submission_timestamp": time.time(),
            }
            self.save_state()

        if entry_mode in ("CHANNEL_SWING", "WILD_SWING") or is_d0:
            if not valid_entry_atr(atr) and entry_mode == "CHANNEL_SWING":
                self.log(f"ENTRY_GATE {symbol} WAIT_INVALID_ENTRY_ATR", "WARNING")
                return False
            try:
                if entry_mode == "CHANNEL_SWING":
                    init_stop = structural_stop if structural_stop is not None else (sl if sl and sl > 0 else None)
                    initialize_atr_protection({'entry_mode': 'CHANNEL_SWING'}, price, side, atr,
                                              initial_stop=init_stop)
            except (ValueError, TypeError):
                if entry_context.get("manual_entry") is not True:
                    return False
            tp = 0.0
            if entry_mode == "WILD_SWING":
                sl = 0.0
        else:
            try:
                validate_sl_tp_pair(price, side, sl, tp)
            except ValueError as exc:
                self.log(f"🛑 {symbol} 進場前 SL/TP 驗證失敗：{exc}", "WARNING")
                return False

        # ──【下單前最終物理防呆鎖 (Pre-Order Guard)】──
        # 在送出開倉下單邏輯前的最後一刻，重新比對最新報價與當前 K 棒開盤價
        if entry_context.get("entry_method_authority") == "MTF_KC_STATE_MACHINE":
            quote_provider = getattr(self, "wait_quote_provider", None)
            if not callable(quote_provider):
                self.log(
                    f"🛑 MTF_KC_PREORDER_BLOCK {symbol}: 缺少即時報價來源",
                    "CRITICAL",
                )
                return False
            try:
                quote_snapshot = quote_provider(symbol)
                latest_quote = float(quote_snapshot["price"])
                observed_at = float(quote_snapshot["observed_at"])
                from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS
                quote_fresh = (
                    math.isfinite(latest_quote)
                    and latest_quote > 0
                    and math.isfinite(observed_at)
                    and 0 <= time.monotonic() - observed_at
                    <= WATCHDOG_MAX_TIMEOUT_SECONDS
                )
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                self.log(
                    f"🛑 MTF_KC_PREORDER_BLOCK {symbol}: 即時報價無效 ({exc})",
                    "CRITICAL",
                )
                return False
            if not quote_fresh:
                self.log(
                    f"🛑 MTF_KC_PREORDER_BLOCK {symbol}: 即時報價過期",
                    "CRITICAL",
                )
                return False
            final_frame = entry_context.get("entry_gate_frame")
            frame_15m = entry_context.get("frame_15m")
            from core.services.mtf_kc_state_machine import evaluate_mtf_entry
            allow_colorless_reverse = (
                entry_context.get("entry_method_allow_same_bar_after_close") is True
                and entry_context.get("mtf_cycle_reverse_after_close") is True
                and entry_context.get("mtf_colorless_reverse") is True
            )
            final_evaluation = evaluate_mtf_entry(
                final_frame,
                frame_15m,
                quote=latest_quote,
                side=side,
                pending_candidate=(
                    None
                    if allow_colorless_reverse
                    else entry_context.get("mtf_pending_candidate")
                ),
                allow_colorless_reverse=allow_colorless_reverse,
            )
            if not final_evaluation.get("allowed"):
                self.log(
                    f"🛑 MTF_KC_PREORDER_BLOCK {symbol}: "
                    f"{final_evaluation.get('reason')}",
                    "CRITICAL",
                )
                return False
            price = latest_quote
            atr = float(final_evaluation["ltf_atr"])
            entry_context["entry_gate_quote"] = latest_quote
            entry_context["mtf_final_evaluation"] = final_evaluation

        _guard_frame = (
            entry_context.get("entry_gate_frame")
            if entry_context.get("entry_method_authority") == "MTF_KC_STATE_MACHINE"
            else entry_context.get("frame")
        )
        if _guard_frame is None:
            _guard_frame = entry_context.get("frame")
        if _guard_frame is None:
            _guard_frame = entry_context.get("entry_gate_frame")
        if _guard_frame is None:
            _guard_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)

        from core.services.lobster_5m_policy import (
            lobster_5m_policy_enabled,
            lobster_last_entry_5m_bar_ms,
            lobster_5m_state_entry_authorized,
        )
        _lobster_policy_active = lobster_5m_policy_enabled(symbol)
        _lobster_entry_meta = entry_context.get("meta") or entry_context
        _lobster_frame_5m = _lobster_entry_meta.get("frame_5m")
        if _lobster_frame_5m is None:
            _lobster_frame_5m = (
                getattr(_guard_frame, "attrs", {}).get("df_5m")
                if _guard_frame is not None else None
            )
        _lobster_last_entry_5m_bar_ms = lobster_last_entry_5m_bar_ms(self, symbol)
        _lobster_verified_entry = bool(
            _lobster_policy_active
            and lobster_5m_state_entry_authorized(
                _lobster_entry_meta.get("lobster_3m1m_state_entry")
                or _lobster_entry_meta.get("lobster_5m_state_entry"),
                side,
                frame_1m=_guard_frame,
                frame_3m=_lobster_entry_meta.get("frame_3m"),
                frame_5m=_lobster_frame_5m,
                quote=price,
                quote_timestamp=(
                    _lobster_entry_meta.get("quote_timestamp")
                    or _lobster_entry_meta.get("quote_timestamp_ms")
                ),
                last_entry_5m_bar_ms=_lobster_last_entry_5m_bar_ms,
                symbol=symbol,
            )
        )
        _lobster_manual_entry = bool(
            _lobster_entry_meta.get("manual_entry") in (True, "true", "TRUE")
            or _lobster_entry_meta.get("is_manual") in (True, "true", "TRUE")
            or str(_lobster_entry_meta.get("source") or "").upper() == "MANUAL"
        )
        _wait_authority_entry = (
            _lobster_entry_meta.get("entry_authority") == "WAIT"
        )
        if (
            _lobster_policy_active
            and not _lobster_manual_entry
            and not _wait_authority_entry
            and not _lobster_verified_entry
        ):
            self.open_reject_reasons[symbol] = "BLOCKED_LOBSTER_FINAL_5M_STATE_REVALIDATION"
            self.log(
                f"ENTRY_GATE {symbol} BLOCKED_LOBSTER_FINAL_5M_STATE_REVALIDATION",
                "WARNING",
            )
            return False
        if _lobster_verified_entry:
            state_machines = getattr(self, "_step4_state_machines", {})
            state_machine = (
                state_machines.get(symbol)
                if isinstance(state_machines, dict) else None
            )
            if state_machine is not None:
                from core.services.candle_data import closed_entry_candles
                from core.services.post_exit_reentry_guard import (
                    lobster_post_exit_reentry_problem,
                )

                closed_1m = closed_entry_candles(_guard_frame)
                if not closed_1m.empty:
                    post_exit_problem = lobster_post_exit_reentry_problem(
                        state_machine,
                        _guard_frame,
                        signal_bar_ms=closed_1m.iloc[-1].get("timestamp"),
                        now_ms=(
                            _lobster_entry_meta.get("quote_timestamp")
                            or _lobster_entry_meta.get("quote_timestamp_ms")
                        ),
                    )
                    if post_exit_problem:
                        self.open_reject_reasons[symbol] = post_exit_problem
                        self.log(
                            f"POST_CLOSE_REENTRY_BLOCK {symbol} {side}: {post_exit_problem}",
                            "WARNING",
                        )
                        return False

        from core.services.entry_contract import (
            automatic_entry_kc_structure_problem,
            post_close_reentry_problem,
        )
        structure_problem = (
            None
            if _lobster_verified_entry or _wait_authority_entry
            else automatic_entry_kc_structure_problem(
                side,
                _guard_frame,
                entry_context,
                reason,
                account=self,
                symbol=symbol,
            )
        )
        if structure_problem:
            self.open_reject_reasons[symbol] = structure_problem
            self.log(
                f"[攔截開單] KC 整體處於水平箱體或三軌未同步，放棄進場 "
                f"{symbol} {side}: {structure_problem}",
                "WARNING",
            )
            return False
        post_close_problem = (
            None
            if _lobster_verified_entry or _wait_authority_entry
            else post_close_reentry_problem(
                self,
                symbol,
                side,
                _guard_frame,
                frame_15m=entry_context.get("frame_15m"),
                entry_context=entry_context,
                reason=reason,
            )
        )
        if post_close_problem:
            self.open_reject_reasons[symbol] = post_close_problem
            self.log(
                f"POST_CLOSE_REENTRY_BLOCK {symbol} {side}: {post_close_problem}",
                "WARNING",
            )
            return False

        from core.services.entry_contract import entry_candle_color_problem
        _is_manual_paper = bool(
            isinstance(entry_context, dict)
            and (
                entry_context.get("manual_entry") in (True, "true", "TRUE")
                or str(entry_context.get("source") or "").upper() == "MANUAL"
            )
        )
        color_problem = (
            None
            if _is_manual_paper or _lobster_verified_entry or entry_context.get("entry_authority") == "WAIT"
            else entry_candle_color_problem(
                _guard_frame, price, side.upper(), symbol=symbol,
            )
        )
        if color_problem:
            self.open_reject_reasons[symbol] = color_problem
            self.log(f"ENTRY_CANDLE_COLOR_VETO {symbol} {side}: {color_problem}", "CRITICAL")
            return False

        try:
            frozen_atr = float(atr or 0.0)
        except (TypeError, ValueError, OverflowError):
            frozen_atr = 0.0
        if not math.isfinite(frozen_atr) or frozen_atr <= 0:
            self.open_reject_reasons[symbol] = "PAPER_ENTRY_ATR_INVALID"
            self.log(
                f"PAPER_DUAL_TREND_ENTRY_VETO {symbol} side={side} reason=PAPER_ENTRY_ATR_INVALID",
                "WARNING",
            )
            return False
        entry_context = dict(entry_context or {})
        entry_context["entry_atr"] = frozen_atr
        entry_context["signal_atr"] = frozen_atr
        if POSITION_HARD_STOPS_ENABLED and not _lobster_policy_active:
            hard_stop_dist = max(3.0 * frozen_atr, float(price) * 0.015)
            hard_stop_dist = min(hard_stop_dist, float(price) * 0.02)
            entry_context["initial_sl"] = (
                float(price) - hard_stop_dist
                if str(getattr(side, "value", side)).upper() == "LONG"
                else float(price) + hard_stop_dist
            )
            if not math.isfinite(entry_context["initial_sl"]) or entry_context["initial_sl"] <= 0:
                self.open_reject_reasons[symbol] = "PAPER_ENTRY_ATR_STOP_INVALID"
                return False
            entry_context["initial_risk"] = hard_stop_dist
            sl = entry_context["initial_sl"]
        else:
            for key in ("sl", "stop_loss", "atr_sl", "initial_sl", "initial_risk"):
                entry_context.pop(key, None)
            sl = 0.0

        leverage = leverage or (
            get_signal_leverage(symbol, signal_score) if signal_score is not None else get_leverage(symbol)
        )
        # 市價/對手價單計入不利滑點；Maker限價成交使用原掛單價。
        if apply_slippage:
            execution_price = price * (1 + SLIPPAGE_PCT) if side == "LONG" else price * (1 - SLIPPAGE_PCT)
        else:
            execution_price = price
        if apply_slippage:
            sl_distance = abs(price - sl) if (sl is not None and sl > 0) else 0.0
            tp_distance = abs(tp - price) if (tp is not None and tp > 0) else 0.0
            if sl is not None and sl > 0:
                sl = execution_price - sl_distance if side == "LONG" else execution_price + sl_distance
            if tp_distance > 0:
                tp = execution_price + tp_distance if side == "LONG" else execution_price - tp_distance
        if entry_mode in ("EXHAUSTION_SNIPER", "PIVOT_TURN"):
            # 市價滑價後，以實際成交價重算精確 1.2% 硬停損。
            sl = execution_price * (
                1.0 - EXHAUSTION_SNIPER_STOP_LOSS_PCT
                if side == "LONG"
                else 1.0 + EXHAUSTION_SNIPER_STOP_LOSS_PCT
            )
        if entry_mode in ("CHANNEL_SWING", "WILD_SWING"):
            sl = 0.0 if DISABLE_STOP_LOSS else (sl or 0.0)
            tp = 0.0
        elif CONTINUOUS_PIVOT_ONLY:
            sl = 0.0
            tp = 0.0
        elif DISABLE_STOP_LOSS and entry_mode not in ("EXHAUSTION_SNIPER", "PIVOT_TURN"):
            sl = 0.0
        else:
            # Ensure SL is on correct side and at least a conservative minimum distance
            try:
                if sl is not None and sl > 0:
                    effective_atr = atr if atr and atr > 0 else execution_price * 0.015
                    min_dist = max(execution_price * MIN_SL_DISTANCE_PCT, effective_atr * STOP_LOSS_MULTIPLIER)
                    if side == "LONG":
                        if sl >= execution_price - 1e-12:
                            sl = execution_price - min_dist
                    else:
                        if sl <= execution_price + 1e-12:
                            sl = execution_price + min_dist
                    sl = cap_stop_loss_to_margin_risk(execution_price, side, sl, leverage)
                else:
                    sl = 0.0
            except Exception:
                sl = 0.0
        from core.services.order_sizing import raw_order_qty
        qty = float(raw_order_qty(amount_usdt, leverage, execution_price))
        notional = amount_usdt * leverage
        self.log(
            f"🧮 [資金換算] {symbol} | 本金保證金={amount_usdt:.4f}U, 槓桿={leverage}x, "
            f"名義價值={notional:.4f}U, 價格={execution_price:.6g}, 下單數量(qty)={qty:.4f}",
            "INFO"
        )
        fee = qty * execution_price * TAKER_FEE_RATE
        required_balance = amount_usdt + fee
        if self.get_available_balance() + 1e-12 < required_balance:
            self.log(
                f"🛑 {symbol} 可用餘額不足以支付保證金及開倉費："
                f"需要 {required_balance:.8f} USDT，可用 {self.get_available_balance():.8f} USDT",
                "WARNING",
            )
            return False
        entry_context_clean = {
            key: value for key, value in dict(entry_context or {}).items()
            if key in ENTRY_CONTEXT_KEYS
        }
        # v8.2 Final：訊號ATR = 訊號確認根前一根已收線 ATR（frame 慣例：iloc[-1]=盤中/最新已收線，iloc[-2]=前一根，
        # 訊號確認根=iloc[-2]，故 atr[-3] 相對「盤中棒起點」的三根偏移），開倉時凍結為全系統唯一 ATR 尺度。
        # 資料無效/不足 3 根時 Fail-Closed：拒絕開倉（CHANNEL_SWING 為唯一自動入口）。
        if entry_mode == "CHANNEL_SWING":
            _sig_frame = entry_context_clean.get("frame")
            if _sig_frame is None or (
                isinstance(_sig_frame, pd.DataFrame) and _sig_frame.empty
            ):
                _sig_frame = (entry_context or {}).get("entry_gate_frame")
            try:
                if (_sig_frame is None or len(_sig_frame) < 3):
                    if (entry_context_clean.get("manual_entry") or entry_context_clean.get("source") == "MANUAL") and atr and math.isfinite(float(atr)) and float(atr) > 0:
                        _sig_atr_val = float(atr)
                    else:
                        self.open_reject_reasons[symbol] = "BLOCKED_SIGNAL_ATR_DATA_INVALID"
                        self.log(
                            f"🛑 SIGNAL_ATR_FAIL_CLOSED {symbol}: 訊號ATR 資料不足（需至少 3 根 K 線），拒絕開倉",
                            "CRITICAL",
                        )
                        return False
                else:
                    _sig_atr_val = float(_sig_frame.iloc[-3].get("atr") or 0.0)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
                _sig_atr_val = 0.0
            if not math.isfinite(_sig_atr_val) or _sig_atr_val <= 0:
                if (entry_context_clean.get("manual_entry") or entry_context_clean.get("source") == "MANUAL") and atr and math.isfinite(float(atr)) and float(atr) > 0:
                    _sig_atr_val = float(atr)
                else:
                    self.open_reject_reasons[symbol] = "BLOCKED_SIGNAL_ATR_INVALID"
                    self.log(
                        f"🛑 SIGNAL_ATR_FAIL_CLOSED {symbol}: 訊號ATR 無效（atr[-3] 非正數），拒絕開倉",
                        "CRITICAL",
                    )
                    return False
            entry_context_clean["signal_atr"] = _sig_atr_val
            self.log(
                f"🧊 SIGNAL_ATR_FROZEN {symbol}: 訊號ATR={_sig_atr_val:.8g}（開倉凍結，全系統唯一 ATR 尺度）",
                "INFO",
            )
        entry_context = entry_context_clean

        OrderAuditTrail.record_order_dispatch(
            symbol=symbol,
            side=side,
            signal_id=signal_id,
            amount_usdt=amount_usdt,
            leverage=leverage,
            quote_price=price,
            in_position=is_top_up,
            account=self,
        )
        self.balance -= (amount_usdt + fee)
        trend_managed = bool(
            entry_context.get("managed_by_bot")
            or entry_context.get("trend_lock_managed")
        )
        if trend_managed:
            tp = 0.0
        if entry_context.get("initial_sl") is not None:
            entry_context["initial_sl"] = sl
            entry_context["initial_risk"] = abs(execution_price - sl)
        if not POSITION_HARD_STOPS_ENABLED:
            sl = 0.0
        now = __import__('time').time()
        
        if is_top_up:
            pos = self.positions[symbol]
            old_qty = pos["qty"]
            old_price = pos["entry_price"]
            new_qty = old_qty + qty
            new_price = (old_qty * old_price + qty * execution_price) / new_qty
            
            pos["qty"] = new_qty
            pos["entry_price"] = new_price
            pos["margin"] = pos.get("margin", 0.0) + amount_usdt
            pos["reason"] = f"{pos.get('reason', '')} + 加碼({reason})"
            
            meta = self.position_meta.get(symbol, {})
            meta["is_half_closed"] = False
            self.position_meta[symbol] = meta
            self.log(f"📈 [加碼成功] {symbol} {side}，投入 {amount_usdt:.2f}U，新均價 {new_price:.6g}，總數量 {new_qty:.6g}", "SUCCESS")
        else:
            from core.services.exits.hard_stop_service import NEW_POSITION_LOSS_POLICY

            entry_context["position_loss_policy"] = NEW_POSITION_LOSS_POLICY
            if is_lobster_policy_active:
                entry_context.pop("lobster_1m_kc_exit_state_v1", None)
                entry_context.pop("lobster_intrabar_exit_state_v1", None)
                entry_context.pop("highest_price", None)
                entry_context.pop("lowest_price", None)
            pos = {
                "symbol": symbol,
                "side": side,
                "entry_price": execution_price,
                "qty": qty,
                "margin": amount_usdt,
                "leverage": leverage,
                "sl": sl,
                "tp": tp if not DISABLE_TAKE_PROFIT else 0.0,
                "atr": atr if atr > 0 else execution_price * 0.015,
                "open_timestamp": now,
                "open_time": get_taipei_now_str(),
                "reason": reason,
                "signal_score": signal_score,
                "mark_price": execution_price,
                "unrealized_pnl": 0.0,
                "peak_pnl_pct": 0.0,
                "profit_alert": False,
                "trend_lock_state": {"side": side, "outer_rail_touched": False},
                **entry_context,
            }
            if is_lobster_policy_active:
                pos["highest_price"] = execution_price
                pos["lowest_price"] = execution_price
            if entry_mode == "CHANNEL_SWING":
                initialize_atr_protection(pos, execution_price, side, atr, initial_stop=structural_stop)
                entry_context.update({key: pos[key] for key in
                                      ("entry_atr", "atr_sl", "atr_tp", "atr_protection_version",
                                       "initial_sl", "initial_risk")})
                sl, tp = pos["sl"], pos["tp"]
            self.positions[symbol] = pos
            self.position_meta[symbol] = {
                "sl": sl, "tp": 0.0, "atr_tp": 0.0, "atr": pos["atr"],
                "open_timestamp": now, "open_time": pos["open_time"],
                "reason": reason, "signal_score": signal_score,
                "is_breakeven_moved": False,
                "highest_pnl_pct": 0.0,
                "peak_profit_updated_at": now,
                "is_half_closed": False,
                "trend_lock_state": pos["trend_lock_state"],
                **entry_context,
            }
            if is_lobster_policy_active:
                self.position_meta[symbol]["highest_price"] = execution_price
                self.position_meta[symbol]["lowest_price"] = execution_price
            from core.services.post_exit_reentry_guard import (
                record_lobster_reentry_fill,
            )
            record_lobster_reentry_fill(
                self, symbol, side, entry_context,
            )
            if (entry_mode not in ('CHANNEL_SWING', 'WILD_SWING')
                    and not trend_managed):
                # 自動掛出 50% Limit TP1
                tp1_distance = pos["atr"] * 1.5 if pos["atr"] > 0 else execution_price * 0.025
                limit_tp1_price = execution_price + tp1_distance if side == "LONG" else execution_price - tp1_distance
            
                be_distance = pos["atr"] * 0.8 if pos["atr"] > 0 else execution_price * 0.015
                breakeven_trigger_price = execution_price + be_distance if side == "LONG" else execution_price - be_distance
            
                meta = self.position_meta[symbol]
                meta["limit_tp1_price"] = limit_tp1_price
                meta["limit_tp1_filled"] = False
                meta["breakeven_trigger_price"] = breakeven_trigger_price
                self.log(f"📝 [Limit TP1 已掛單] {symbol} {side} 預設掛出 50% 限價止盈於 {limit_tp1_price:.8g} (距離 {tp1_distance:.8g})", "INFO")

        self.trades.insert(0, {
            "id": int(now * 1000),
            "time": get_taipei_now_str("%m/%d %H:%M:%S"),
            "symbol": symbol,
            "action": f"OPEN_{side}",
            "side": side,
            "price": round(execution_price, 8),
            "qty": round(qty, 8),
            "amount": amount_usdt,
            "fee": round(fee, 4),
            "pnl": 0.0,
            "status": "OPEN",
            "leverage": leverage,
            "signal_score": signal_score,
            "reason": reason,
            "sl": sl,
            "tp": pos["tp"],
            # 監控：預估淨風報比（projected_net_rr）與獲利空間百分比
            **({
                "projected_net_rr": (lambda rp: (compute_net_reward_risk(execution_price, sl, rp)[0] if rp and rp > 0 else None))(float(entry_context.get("bounce_target_pct") or entry_context.get("profit_room_pct") or 0.0)),
                "profit_room_pct": float(entry_context.get("profit_room_pct") or entry_context.get("bounce_target_pct") or 0.0),
            } if entry_context else {}),
            **entry_context,
        })
        fill_note = "含滑點" if apply_slippage else "Maker限價成交"

        if is_d0:
            self.d0_in_flight_state.pop(symbol, None)
            self.d0_consumed_state[symbol] = d0_event_id

        from core.services.exits.trend_lock import claim_filled_trend_cycle
        claim_filled_trend_cycle(
            self, symbol, side, str(entry_context.get("trend_cycle_key") or ""),
            str(entry_context.get("trend_cycle_timeframe") or "60000ms"),
        )

        self.log(
            f"🚀 [紙上交易] 開倉成功 [{side}] {symbol} @ {execution_price:.6g} "
            f"({leverage}x，{fill_note}，SL={sl:.6g}, TP={pos['tp']:.6g})",
            "SUCCESS",
        )
        self.save_state()
        OrderAuditTrail.record_exchange_return(
            symbol=symbol,
            side=side,
            signal_id=signal_id,
            order_id="PAPER_" + signal_id,
            status="PAPER_FILLED",
            filled_qty=qty,
            avg_price=execution_price,
            account=self,
        )
        # ──【全鏈路審計階段 5：持倉狀態同步】──
        OrderAuditTrail.record_position_sync(
            symbol=symbol,
            side=side,
            signal_id=signal_id,
            actual_positions=self.positions,
            account=self,
        )
        return True

    async def place_limit_entry(
        self,
        symbol: str,
        side: str,
        target_price: float,
        amount_usdt: float,
        sl: float,
        tp: float,
        reason: str,
        atr: float = 0.0,
        leverage: int = None,
        signal_score: int = None,
        post_only: bool = True,
        entry_context: dict = None,
        timeframe: str = "3m",
    ) -> bool:
        """非Post-Only對手價單立即成交；Post-Only保留至市價穿越掛單價。"""
        from core.config import ENTRY_SUBMISSION_ENABLED
        if not ENTRY_SUBMISSION_ENABLED:
            self.log(
                f"ENTRY_GATE {symbol} BLOCKED_ENTRY_SUBMISSION_DISABLED",
                "WARNING",
            )
            return False
        from core.services.entry_firewall import validate_account_entry
        await validate_account_entry(self, symbol, side, entry_context)
        if str((entry_context or {}).get("entry_mode", "")).upper() == "CHANNEL_SWING" and not valid_entry_atr(atr):
            self.log(f"ENTRY_GATE {symbol} WAIT_INVALID_ENTRY_ATR", "WARNING")
            return False
        if not post_only:
            return await self.open_position(
                symbol, side, target_price, amount_usdt, sl, tp, reason,
                atr=atr, leverage=leverage, signal_score=signal_score,
                entry_context=entry_context,
            )

        # DCA 分批掛單處理
        entry_ctx = dict(entry_context or {})
        is_dca_call = "dca_stage" in entry_ctx
        if ENABLE_DCA_LIMIT and not is_dca_call:
            entry_ctx["dca_stage"] = 1
            entry_ctx["dca_base_price"] = float(target_price)
            entry_ctx["dca_original_amount"] = float(amount_usdt)
            amount_usdt = amount_usdt / 3.0

        if symbol in self.positions:
            held = self.positions[symbol]
            held_mode = str(
                held.get("entry_mode")
                or self.position_meta.get(symbol, {}).get("entry_mode")
                or ""
            ).upper()
            dca_stage = entry_ctx.get("dca_stage")
            valid_dca_top_up = bool(
                ENABLE_DCA_LIMIT
                and is_dca_call
                and isinstance(dca_stage, (int, float))
                and int(dca_stage) >= 2
                and str(held.get("side") or "").upper() == str(side or "").upper()
                and held_mode != "CHANNEL_SWING"
            )
            is_manual = entry_context is not None and entry_context.get("manual_entry") is True
            if not valid_dca_top_up and not is_manual:
                return False
        elif symbol in self.pending_limit_orders or symbol in self.closing_lock:
            is_manual = entry_context is not None and entry_context.get("manual_entry") is True
            if not is_manual:
                return False

        if signal_score is not None and signal_score < MIN_OPEN_SIGNAL_SCORE:
            self.log(
                f"🛑 {symbol} 訊號分數 {signal_score} 低於 {MIN_OPEN_SIGNAL_SCORE} 分下限，拒絕掛單",
                "WARNING",
            )
            return False
        if amount_usdt <= 0 or self.get_available_balance() < amount_usdt:
            return False
        try:
            validate_sl_tp_pair(target_price, side, sl, tp)
        except ValueError as exc:
            self.log(f"🛑 {symbol} 進場前 SL/TP 驗證失敗：{exc}", "WARNING")
            return False

        current_price = self.latest_prices.get(symbol)
        # If we don't have a latest market price for this symbol, skip the maker-range sanity check
        if current_price is not None and float(current_price) > 0:
            from core.config import get_maker_limit_offset_pct, MAKER_LIMIT_ORDER_MIN_OFFSET_PCT
            offset_pct = get_maker_limit_offset_pct(current_price, float(atr or 0.0), timeframe=timeframe)
            if side == "LONG":
                min_price = current_price * (1.0 - offset_pct)
                max_price = current_price * (1.0 - MAKER_LIMIT_ORDER_MIN_OFFSET_PCT)
                if target_price < min_price or target_price > max_price:
                    self.log(
                        f"🛑 {symbol} 多單掛單超出合理回踩區：目標價 {target_price:.8g} 不在 {min_price:.8g}～{max_price:.8g} 之間，拒絕掛單（週期={timeframe}, ATR={atr:.6g}, offset={offset_pct:.4%}）",
                        "WARNING",
                    )
                    return False
            elif side == "SHORT":
                min_price = current_price * (1.0 + MAKER_LIMIT_ORDER_MIN_OFFSET_PCT)
                max_price = current_price * (1.0 + offset_pct)
                if target_price < min_price or target_price > max_price:
                    self.log(
                        f"🛑 {symbol} 空單掛單超出合理回踩區：目標價 {target_price:.8g} 不在 {min_price:.8g}～{max_price:.8g} 之間，拒絕掛單（週期={timeframe}, ATR={atr:.6g}, offset={offset_pct:.4%}）",
                        "WARNING",
                    )
                    return False

        # ──【下單前最終物理防呆鎖 (Pre-Order Guard)】──
        # 在送出開倉下單邏輯前的最後一刻，重新比對最新報價與當前 K 棒開盤價
        _guard_frame = entry_context.get("frame")
        if _guard_frame is None:
            _guard_frame = entry_context.get("entry_gate_frame")
        if _guard_frame is None:
            _guard_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)

        from core.services.entry_contract import entry_candle_color_problem
        _is_manual_paper_limit = bool(
            isinstance(entry_context, dict)
            and (
                entry_context.get("manual_entry") in (True, "true", "TRUE")
                or str(entry_context.get("source") or "").upper() == "MANUAL"
            )
        )
        color_problem = (
            None
            if _is_manual_paper_limit
            else entry_candle_color_problem(_guard_frame, price, side.upper(), symbol=symbol)
        )
        if color_problem:
            self.open_reject_reasons[symbol] = color_problem
            self.log(f"ENTRY_CANDLE_COLOR_VETO {symbol} {side}: {color_problem}", "CRITICAL")
            return False

        leverage = leverage or (
            get_signal_leverage(symbol, signal_score)
            if signal_score is not None else get_leverage(symbol)
        )
        estimated_fee = amount_usdt * leverage * TAKER_FEE_RATE
        required_balance = amount_usdt + estimated_fee
        if self.get_available_balance() + 1e-12 < required_balance:
            self.log(
                f"🛑 {symbol} 可用餘額不足以支付掛單保證金及開倉費："
                f"需要 {required_balance:.8f} USDT，可用 {self.get_available_balance():.8f} USDT",
                "WARNING",
            )
            return False
        self.pending_limit_orders[symbol] = {
            "side": side,
            "target_price": float(target_price),
            "amount_usdt": float(amount_usdt),
            "sl": float(sl),
            "tp": float(tp),
            "reason": reason,
            "atr": float(atr),
            "leverage": leverage,
            "signal_score": signal_score,
            "placed_at": time.time(),
            "post_only": True,
            "entry_context": {
                key: value for key, value in entry_ctx.items()
                if key in ENTRY_CONTEXT_KEYS
            },
        }
        dca_note = f" (DCA 階 {entry_ctx['dca_stage']})" if "dca_stage" in entry_ctx else ""
        self.log(f"📝 [紙上Maker掛單] {symbol} {side} @ {target_price:.8g}{dca_note}，等待觸價", "INFO")
        self.save_state()
        return True

    async def check_pending_limit_orders(self) -> None:
        """模擬掛單；支撐反轉單觸價後須先確認回收，避免接住持續下跌。"""
        from core.config import ENTRY_SUBMISSION_ENABLED, is_entry_disabled
        for symbol, info in list(self.pending_limit_orders.items()):
            if not ENTRY_SUBMISSION_ENABLED or is_entry_disabled(symbol):
                reason = (
                    "ENTRY_SUBMISSION_DISABLED"
                    if not ENTRY_SUBMISSION_ENABLED else "ENTRY_DISABLED_SYMBOL"
                )
                await self.cancel_pending_limit(symbol, reason)
                continue
            current_price = self.latest_prices.get(symbol)
            if current_price is None:
                continue
            side = info["side"]
            target = float(info["target_price"])
            threshold_pct = PAPER_MAKER_FILL_PENETRATION_PCT
            touched = (
                (side == "LONG" and current_price <= target * (1.0 - threshold_pct))
                or (side == "SHORT" and current_price >= target * (1.0 + threshold_pct))
            )
            entry_mode = (info.get("entry_context") or {}).get("entry_mode")

            entry_context = info.get("entry_context") or {}
            selective_reclaim = (
                bool(entry_context.get("high_readiness_low_room"))
                or float(entry_context.get("btc_allocation_factor") or 1.0) < 1.0
            )
            if (
                entry_mode == "SUPPORT_PULLBACK"
                and (PAPER_SUPPORT_PULLBACK_REQUIRE_RECLAIM or selective_reclaim)
            ):
                if not info.get("touched_at"):
                    if touched:
                        info["touched_at"] = time.time()
                        info["touch_price"] = float(current_price)
                        self.log(
                            f"👀 [紙上支撐觸價] {symbol} {side} @ {current_price:.8g}，"
                            f"等待回收 {SUPPORT_PULLBACK_RECLAIM_ATR_MULT:.2f} ATR 確認承接",
                            "INFO",
                        )
                        self.save_state()
                    continue

                atr = max(float(info.get("atr") or 0.0), target * 1e-6)
                adverse = target - current_price if side == "LONG" else current_price - target
                if adverse >= atr * SUPPORT_PULLBACK_MAX_ADVERSE_ATR_MULT:
                    self.pending_limit_orders.pop(symbol, None)
                    self.log(
                        f"↩️ [紙上反轉撤單] {symbol}：觸價後反向穿越 "
                        f"{adverse / atr:.2f} ATR，承接失敗",
                        "INFO",
                    )
                    self.save_state()
                    continue

                waited = time.time() - float(info["touched_at"])
                reclaim = atr * SUPPORT_PULLBACK_RECLAIM_ATR_MULT
                reclaimed = (
                    current_price >= target + reclaim if side == "LONG"
                    else current_price <= target - reclaim
                )
                if waited < SUPPORT_PULLBACK_RECLAIM_MIN_SEC or not reclaimed:
                    continue

                entry_ctx = dict(info.get("entry_context") or {})
                if entry_ctx.get("profit_profile") == "BOUNCE":
                    reward_pct = float(entry_ctx.get("bounce_target_pct") or 0.0)
                    if reward_pct > 0:
                        projected_entry = current_price * (
                            1 + SLIPPAGE_PCT if side == "LONG" else 1 - SLIPPAGE_PCT
                        )
                        stop_distance = abs(current_price - float(info["sl"]))
                        projected_sl = (
                            projected_entry - stop_distance
                            if side == "LONG" else projected_entry + stop_distance
                        )
                        net_rr, _, _ = compute_net_reward_risk(
                            projected_entry, projected_sl, reward_pct,
                        )
                        required_net_rr = (
                            STRUCTURED_MIN_NET_REWARD_RISK
                            if STRUCTURED_NET_RR_FILTER_ENABLED
                            else STRUCTURED_NET_RR_HARD_FLOOR
                        )
                        if net_rr + 1e-12 < required_net_rr:
                            self.pending_limit_orders.pop(symbol, None)
                            self.log(
                                f"↩️ [紙上反轉撤單] {symbol}：回收後淨風報比 "
                                f"{net_rr:.2f}:1 低於 {required_net_rr:.2f}:1",
                                "INFO",
                            )
                            self.save_state()
                            continue

                self.pending_limit_orders.pop(symbol, None)
                entry_ctx.update({
                    "touch_price": info.get("touch_price", target),
                    "reclaim_confirmed": True,
                    "reclaim_wait_sec": round(waited, 1),
                })
                opened = await self.open_position(
                    symbol, side, current_price, info["amount_usdt"], info["sl"], info["tp"],
                    info["reason"], atr=info["atr"], leverage=info["leverage"],
                    signal_score=info["signal_score"], entry_context=entry_ctx,
                    apply_slippage=True,
                )
                if opened:
                    self.log(
                        f"✅ [紙上反轉確認成交] {symbol} {side} @ {current_price:.8g}｜"
                        f"觸價後等待 {waited:.0f}秒、回收 {SUPPORT_PULLBACK_RECLAIM_ATR_MULT:.2f} ATR",
                        "SUCCESS",
                    )
                continue

            if not touched:
                continue
            self.pending_limit_orders.pop(symbol, None)
            opened = await self.open_position(
                symbol, side, target, info["amount_usdt"], info["sl"], info["tp"],
                info["reason"], atr=info["atr"], leverage=info["leverage"],
                signal_score=info["signal_score"], entry_context=info.get("entry_context"),
                apply_slippage=False,
            )
            if opened:
                self.log(f"✅ [紙上Maker成交] {symbol} {side} @ {target:.8g}", "SUCCESS")

    async def cancel_pending_limit(self, symbol: str, reason: str) -> None:
        if self.pending_limit_orders.pop(symbol, None) is not None:
            self.log(f"↩️ [紙上Maker撤單] {symbol}：{reason}", "INFO")
            self.save_state()

    async def partial_close_position(
        self,
        symbol: str,
        current_price: float,
        close_reason: str,
        fraction: float = 0.5,
        is_manual: bool = False,
    ) -> bool:
        if not is_manual:
            from core.services.math_execution_gate import is_emergency_exit
            if is_emergency_exit(close_reason):
                # Emergency evidence authorizes flattening the position, not
                # leaving an unsafe remainder after a partial reduction.
                return await self.close_position(symbol, current_price, close_reason)
            self.log(
                f"POSITION_PARTIAL_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                "authority=FULL_SWING_HOLD_UNTIL_RAIL_TURN_OR_GROSS_LOCK",
                "INFO",
            )
            return False
        if symbol not in self.positions or symbol in self.closing_lock:
            return False
        try:
            fraction = float(fraction)
            current_price = float(current_price)
        except (TypeError, ValueError, OverflowError):
            return False
        if not (math.isfinite(fraction) and 0 < fraction < 1
                and math.isfinite(current_price) and current_price > 0):
            return False

        position = self.positions[symbol]
        meta = self.position_meta.get(symbol, {})
        from core.services.math_execution_gate import validate_exit_at_execution
        math_allowed, math_reason, math_details = validate_exit_at_execution(
            self, symbol, position, current_price, close_reason,
        )
        if not math_allowed:
            self.log(
                f"POSITION_PARTIAL_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                f"math_gate={math_reason} details={math_details}",
                "WARNING",
            )
            return False
        from core.services.exits.authorized_position_exit import (
            UltimateExitGatekeeper,
        )
        exit_frame = None
        if not is_manual or str(close_reason).strip() != "手動平倉":
            frame_provider = getattr(self, "channel_exit_frame_provider", None)
            if not callable(frame_provider):
                frame_provider = getattr(self, "entry_frame_provider", None)
            try:
                if callable(frame_provider):
                    exit_frame = frame_provider(symbol)
                    if hasattr(exit_frame, "__await__"):
                        exit_frame = await exit_frame
            except Exception as exc:
                self.log(f"ULTIMATE_EXIT_FRAME_REFRESH_FAILED symbol={symbol} error={exc}", "ERROR")
                return False
            if exit_frame is None:
                exit_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)
        if not is_manual:
            from core.services.exits.authorized_position_exit import swing_exit_authorization
            swing_allowed, swing_authority = swing_exit_authorization(
                self, symbol, position, close_reason, current_price, exit_frame, meta,
            )
            if not swing_allowed:
                self.log(
                    f"SWING_HOLD_EXIT_VETO symbol={symbol} reason={close_reason} "
                    f"authority={swing_authority}",
                    "INFO",
                )
                return False
        wave_end_authorized = swing_authority in (
            "VERIFIED_TRUE_SWING_END", "VERIFIED_FIRST_SWING_REVERSAL",
        )
        if not wave_end_authorized and not UltimateExitGatekeeper.can_execute_exit(
            symbol, position, meta, close_reason, current_price,
            is_manual=is_manual, frame=exit_frame,
        ):
            self.log(
                f"POSITION_PARTIAL_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                "authority=PROFIT_CONFIRMED_TRUE_PIVOT_REQUIRED",
                "WARNING",
            )
            return False

        quantity = float(position.get("qty") or 0.0)
        margin = float(position.get("margin") or 0.0)
        if not math.isfinite(quantity) or quantity <= 0 or margin < 0:
            return False
        close_qty = quantity * fraction
        if close_qty <= 0 or close_qty >= quantity:
            return False

        self.closing_lock.add(symbol)
        try:
            self.pending_limit_orders.pop(symbol, None)
            side = position["side"]
            entry_price = float(position["entry_price"])
            execution_price = (
                current_price * (1 - SLIPPAGE_PCT)
                if side == "LONG"
                else current_price * (1 + SLIPPAGE_PCT)
            )
            raw_pnl = (
                (execution_price - entry_price) * close_qty
                if side == "LONG"
                else (entry_price - execution_price) * close_qty
            )
            open_fee = entry_price * close_qty * TAKER_FEE_RATE
            close_fee = execution_price * close_qty * TAKER_FEE_RATE
            net_pnl = raw_pnl - open_fee - close_fee
            margin_closed = margin * fraction

            position["qty"] = quantity - close_qty
            position["margin"] = max(0.0, margin - margin_closed)
            position["is_half_closed"] = True
            meta["is_half_closed"] = True
            meta["channel_short_oversold_partial_close_done"] = True
            from core.services.exits.short_oversold_exit import mark_partial_exit_result
            mark_partial_exit_result(position, meta, completed=True)
            position["unrealized_pnl"] = (
                (current_price - entry_price) * position["qty"]
                * (1 if side == "LONG" else -1)
            )
            self.balance += margin_closed + raw_pnl - close_fee
            self.available_balance = self.balance
            self.realized_pnl += net_pnl

            from core.services.post_profit_lock_gate import profit_exit_fields
            trade_ms = int(time.time() * 1000)
            closed_position = dict(position)
            closed_position["qty"] = close_qty
            self.trades.insert(0, {
                "id": trade_ms,
                **profit_exit_fields(
                    closed_position, close_reason, trade_ms, net_pnl=net_pnl,
                ),
                "time": get_taipei_now_str("%m/%d %H:%M:%S"),
                "symbol": symbol,
                "action": f"PARTIAL_CLOSE_{side}",
                "side": side,
                "price": round(execution_price, 8),
                "qty": round(close_qty, 8),
                "amount": margin_closed,
                "fee": round(open_fee + close_fee, 4),
                "pnl": round(net_pnl, 4),
                "status": "PARTIAL_CLOSED",
                "reason": close_reason,
                **{key: position.get(key) for key in ENTRY_CONTEXT_KEYS},
            })
            self.save_state()
            self.log(
                f"PARTIAL_CLOSE symbol={symbol} side={side} qty={close_qty:.8g} "
                f"remaining={position['qty']:.8g} price={execution_price:.8g} "
                f"net_pnl={net_pnl:+.4f} reason={close_reason}",
                "SUCCESS" if net_pnl >= 0 else "WARNING",
            )
            return True
        finally:
            self.closing_lock.discard(symbol)

    async def close_position(self, symbol: str, current_price: float, close_reason: str, is_manual: bool = False, is_limit: bool = False, limit_price: float = None) -> bool:
        if symbol not in self.positions or symbol in self.closing_lock:
            return False
        position = self.positions[symbol]
        meta = self.position_meta.get(symbol, {})
        from core.services.lobster_5m_policy import lobster_midline_exit_reason
        lobster_midline_candidate = lobster_midline_exit_reason(
            symbol, close_reason,
        )
        from core.services.exits.entry_candle_exit_lock import entry_candle_exit_allowed

        frames = getattr(self, "_channel_exit_frames", {})
        entry_frame = frames.get(symbol) if isinstance(frames, dict) else None
        if not entry_candle_exit_allowed(
            position,
            current_price,
            time.time() * 1000.0,
            close_reason,
            is_manual=is_manual,
            frame=entry_frame,
        ):
            self.log(
                f"ENTRY_CANDLE_EXIT_LOCK symbol={symbol} "
                f"side={position.get('side')} reason={close_reason}",
                "INFO",
            )
            return False
        if not is_manual:
            reason_upper = str(close_reason or "").upper()
            emergency = any(token in reason_upper for token in (
                "HARD_STOP", "CIRCUIT_BREAKER", "WATERFALL", "EMERGENCY",
                "LIQUIDATION", "CATASTROPHIC",
            ))
            from core.services.paper_dual_trend_policy import paper_exit_reason

            frame = getattr(self, "_channel_exit_frames", {}).get(symbol)
            authorized_reason = paper_exit_reason(position, frame, current_price)
            lobster_lock_candidate = str(close_reason).upper() == "EXIT_BY_NET_ROE_PROFIT_LOCK"
            if (
                not emergency
                and not lobster_lock_candidate
                and not lobster_midline_candidate
                and authorized_reason != close_reason
            ):
                self.log(
                    f"PAPER_EXIT_POLICY_VETO symbol={symbol} side={position.get('side')} "
                    f"requested={close_reason} authorized={authorized_reason or 'HOLD'}",
                    "INFO",
                )
                return False
        state = str(position.get("state") or meta.get("state") or "").upper()
        if state in ("MANUAL_REVIEW", "RECONCILIATION_REQUIRED", "HALT") or position.get("manual_review") or meta.get("manual_review"):
            self.log(
                f"POSITION_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                f"state={state or 'MANUAL_REVIEW'} requires_position_reconciliation",
                "CRITICAL",
            )
            return False
        from core.services.math_execution_gate import (
            is_emergency_exit, validate_exit_at_execution,
        )
        math_allowed, math_reason, math_details = validate_exit_at_execution(
            self, symbol, position, current_price, close_reason,
        )
        if not math_allowed:
            self.log(
                f"POSITION_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                f"math_gate={math_reason} details={math_details}",
                "WARNING",
            )
            return False
        mtf_exit_approved = math_reason == "MTF_KC_STATE_MACHINE_EXIT_APPROVED"
        emergency_exit = is_emergency_exit(close_reason)
        from core.services.exits.authorized_position_exit import (
            UltimateExitGatekeeper,
        )
        exit_frame = None
        if (
            not is_manual or str(close_reason).strip() != "手動平倉"
        ):
            frame_provider = getattr(self, "channel_exit_frame_provider", None)
            if not callable(frame_provider):
                frame_provider = getattr(self, "entry_frame_provider", None)
            try:
                if callable(frame_provider):
                    exit_frame = frame_provider(symbol)
                    if hasattr(exit_frame, "__await__"):
                        exit_frame = await exit_frame
            except Exception as exc:
                self.log(f"ULTIMATE_EXIT_FRAME_REFRESH_FAILED symbol={symbol} error={exc}", "ERROR")
                return False
            if exit_frame is None:
                exit_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)
        from core.services.lobster_5m_policy import lobster_close_authority_problem
        frame_3m = getattr(self, "_macro_trend_frame_3m", {})
        frame_3m = frame_3m.get(symbol) if isinstance(frame_3m, dict) else None
        frame_5m = getattr(self, "_macro_trend_frame_5m", {})
        frame_5m = frame_5m.get(symbol) if isinstance(frame_5m, dict) else None
        close_problem = lobster_close_authority_problem(
            symbol, position.get("side", ""), close_reason,
            exit_frame, frame_5m, position=position, current_price=current_price,
            frame_3m=frame_3m,
            metadata=meta,
        )
        if close_problem:
            self.log(
                f"POSITION_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                f"authority={close_problem}", "WARNING",
            )
            return False
        if (
            (not is_manual or str(close_reason).strip() != "手動平倉")
            and not lobster_midline_candidate
            and str(close_reason or "").upper() != "EXIT_BY_HTF_5M_MIDLINE_REVERSAL"
        ):
            from core.gates.holding_protection_gate import is_safety_exit_reason
            from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason
            if ((not is_safety_exit_reason(close_reason)
                    and not is_profit_lock_reason(close_reason))
                    or "RAIL_TURN" in str(close_reason).upper()):
                from core.services.candle_data import kc_midline_exit_hold_evidence

                midline_hold = kc_midline_exit_hold_evidence(
                    exit_frame, position.get("side", ""), slope_only=True,
                )
                if midline_hold.get("hold"):
                    held_symbols = getattr(self, "_kc_midline_hold_this_cycle", None)
                    if not isinstance(held_symbols, set):
                        held_symbols = self._kc_midline_hold_this_cycle = set()
                    held_symbols.add(symbol)
                    self.log(
                        f"POSITION_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                        f"authority=VETO_KC_MIDLINE_DIRECTION_UNCHANGED evidence={midline_hold}",
                        "INFO",
                    )
                    return False
        lobster_authorized_exit = bool(lobster_midline_candidate and close_problem is None)
        lobster_verified_v2_lock = (
            str(close_reason).upper() == "EXIT_BY_NET_ROE_PROFIT_LOCK"
            and close_problem is None
        )
        if not (lobster_verified_v2_lock or lobster_authorized_exit) and not UltimateExitGatekeeper.can_execute_exit(
            symbol, position, meta, close_reason, current_price,
            is_manual=is_manual, frame=exit_frame,
        ):
            self.log(
                f"POSITION_EXIT_BLOCK symbol={symbol} reason={close_reason} "
                "authority=PROFIT_CONFIRMED_TRUE_PIVOT_REQUIRED",
                "WARNING",
            )
            return False
        pivot_exit_approved = math_reason in {
            "PROFIT_CONFIRMED_TRUE_PIVOT_APPROVED",
            "CONFIRMED_5M_TRUE_PIVOT_EXIT_APPROVED",
        }
        if pivot_exit_approved:
            from core.services.exits.strict_true_pivot import persist_profit_pivot_exit

            persist_profit_pivot_exit(self, symbol, position, close_reason, math_details)
        # OUTER_RUN 是最高優先級持倉規則：外軌外的反向 K 不得讓已鎖利
        # Position loss stops are disabled; strategy exits, profit locks, and
        # explicit manual closes continue through their existing authorities.
        outer_run_profit_lock_hold = bool(
            not is_manual
            and (position.get("outer_run_active") or meta.get("outer_run_active"))
            and (position.get("is_breakeven_moved") or meta.get("is_breakeven_moved"))
            and close_reason in (
                "觸發止損 (Stop-Loss)",
                "觸發移動止利 (Trailing Take-Profit)",
            )
        )
        if outer_run_profit_lock_hold:
            reject_key = (symbol, "OUTER_RUN_PROFIT_LOCK_HOLD")
            now_ts = time.time()
            if now_ts - self._auto_close_reject_logged_at.get(reject_key, 0.0) >= 30.0:
                self._auto_close_reject_logged_at[reject_key] = now_ts
                self.log(
                    f"⏸️ [OUTER_RUN死抱] {symbol} 仍在外軌延伸，忽略鎖利平倉；"
                    "等待相反K收盤回到外軌內",
                    "INFO",
                )
            return False
        # 全域停損關閉時，一般自動平倉仍拒絕；已啟動的 USDT 階梯鎖利例外。
        profit_lock_close = bool(
            self.position_meta.get(symbol, {}).get("profit_lock_usdt_armed")
            and close_reason == "觸發移動止利 (Trailing Take-Profit)"
        )
        pv_exit_approved = (math_reason == "PEAK_VALLEY_LOW_LATENCY_EXIT_APPROVED")
        if (DISABLE_STOP_LOSS and not is_manual and not mtf_exit_approved
                and not profit_lock_close and not emergency_exit
                and not lobster_authorized_exit
                and not pivot_exit_approved
                and not pv_exit_approved):
            reject_key = (symbol, close_reason)
            now_ts = time.time()
            if now_ts - self._auto_close_reject_logged_at.get(reject_key, 0.0) >= 30.0:
                self._auto_close_reject_logged_at[reject_key] = now_ts
                self.log(f"⏸️ [自動停損已停用] 拒絕自動平倉 {symbol} ({close_reason})", "INFO")
            return False
        if (not is_manual and not mtf_exit_approved and ONLY_CLOSE_ON_PROFIT and not emergency_exit
                and not lobster_authorized_exit
                and not pivot_exit_approved
                and not pv_exit_approved):
            pos = self.positions[symbol]
            side = pos["side"]
            entry_price = pos["entry_price"]
            qty = pos["qty"]
            exec_close_price = current_price * (1 - SLIPPAGE_PCT) if side == "LONG" else current_price * (1 + SLIPPAGE_PCT)
            raw_pnl = (
                (exec_close_price - entry_price) * qty if side == "LONG"
                else (entry_price - exec_close_price) * qty
            )
            open_fee = qty * entry_price * TAKER_FEE_RATE
            close_fee = qty * exec_close_price * TAKER_FEE_RATE
            total_fee = open_fee + close_fee
            net_pnl = raw_pnl - total_fee
            is_profit_enough = (
                net_pnl >= ONLY_CLOSE_ON_PROFIT_MIN_NET_USDT
                and raw_pnl >= total_fee * CLOSE_ON_PROFIT_MIN_PNL_TO_FEE_RATIO
            )
            if not is_profit_enough:
                self.log(
                    f"Attempted to close position {symbol} {side} ({close_reason}), but skipped: "
                    f"Net PnL is {net_pnl:.4f} USDT, Raw PnL is {raw_pnl:.4f} USDT (Fee: {total_fee:.4f} USDT). "
                    f"Required: Net PnL >= {ONLY_CLOSE_ON_PROFIT_MIN_NET_USDT} USDT and Raw PnL >= {CLOSE_ON_PROFIT_MIN_PNL_TO_FEE_RATIO}x Fee. "
                    f"Entry Price: {entry_price:.6g}, Current Price: {current_price:.6g}, Qty: {qty:.6g}.",
                    "WARNING"
                )
                return False
        self.closing_lock.add(symbol)
        try:
            self.pending_limit_orders.pop(symbol, None)
            pos = self.positions.pop(symbol)
            meta = self.position_meta.pop(symbol, {})
            side = pos["side"]
            entry_price = pos["entry_price"]
            qty = pos["qty"]
            margin = pos.get("margin", 0.0)

            is_ratchet_lock = "RATCHET_PROFIT_LOCK" in str(close_reason) or (is_limit and limit_price is not None)
            if is_ratchet_lock:
                # 限價平倉死守底線，避免市價單穿價暴滑（徹底解決 14 滑到 11）
                exec_close_price = float(limit_price if limit_price is not None else current_price)
            else:
                exec_close_price = current_price * (1 - SLIPPAGE_PCT) if side == "LONG" else current_price * (1 + SLIPPAGE_PCT)
            raw_pnl = (
                (exec_close_price - entry_price) * qty if side == "LONG"
                else (entry_price - exec_close_price) * qty
            )
            open_fee = qty * entry_price * TAKER_FEE_RATE
            close_fee = qty * exec_close_price * TAKER_FEE_RATE
            total_fee = open_fee + close_fee
            net_pnl = raw_pnl - total_fee
            peak_pnl_pct = max(
                float(pos.get("peak_pnl_pct") or 0.0),
                float(meta.get("highest_pnl_pct") or 0.0),
            )
            realized_price_move_pct = (
                (exec_close_price - entry_price) / entry_price
                if side == "LONG"
                else (entry_price - exec_close_price) / entry_price
            )
            # 開倉費已在 open_position() 扣除；這裡只扣平倉費，避免重複計費。
            self.balance += margin + raw_pnl - close_fee
            self.realized_pnl += net_pnl
            self.last_closed_at[symbol] = time.time()
            self.last_closed_side[symbol] = side
            # 平倉後釋放該標的之同週期鎖定 (trend_cycle_lock) 與已交易 K 棒記錄，確保若趨勢延續能立即於下一根動能棒延續開倉！
            if isinstance(getattr(self, "entry_filter_last", None), dict):
                cycle_locks = self.entry_filter_last.get("trend_cycle_lock")
                if isinstance(cycle_locks, dict):
                    cycle_locks.pop(symbol, None)
                persisted_bars = self.entry_filter_last.get("strict_ma3_ma15_last_trade_bar")
                if isinstance(persisted_bars, dict):
                    persisted_bars.pop(symbol, None)

            # 移動止利的SL可能是在價格觸發時「回吐前一波峰值」推上去的，
            # 但下一次檢查價格已跳空穿越（含滑點/手續費），實際平倉價
            # 反而落到成本價以下——這時若仍標示「移動止利」會誤導使用者
            # 以為是獲利了結。用實際淨損益結果覆寫標籤，才能反映真相。
            if close_reason in (
                "觸發移動止利 (Trailing Take-Profit)",
                "觸發止損 (Stop-Loss)",
            ):
                close_reason = (
                    "觸發移動止利 (Trailing Take-Profit)" if net_pnl >= 0
                    else "觸發止損 (Stop-Loss)"
                )

            from core.services.post_profit_lock_gate import profit_exit_fields
            profit_exit_ms = int(time.time() * 1000)
            profit_fields = profit_exit_fields(pos, close_reason, profit_exit_ms, net_pnl=net_pnl)
            from core.services.impulse_breakout import reverse_close_fields
            profit_fields.update(reverse_close_fields(pos, close_reason, profit_exit_ms))
            self.trades.insert(0, {
                "id": profit_exit_ms,
                **profit_fields,
                "time": get_taipei_now_str("%m/%d %H:%M:%S"),
                "symbol": symbol,
                "action": f"CLOSE_{side}",
                "side": side,
                "price": round(exec_close_price, 8),
                "qty": round(qty, 8),
                "amount": margin,
                "fee": round(total_fee, 4),
                "pnl": round(net_pnl, 4),
                "peak_pnl_pct": round(peak_pnl_pct, 8),
                "realized_price_move_pct": round(realized_price_move_pct, 8),
                "profit_capture_ratio": (
                    round(realized_price_move_pct / peak_pnl_pct, 4)
                    if peak_pnl_pct > 0 else None
                ),
                "status": "CLOSED",
                "reason": close_reason,
                **{key: pos.get(key) for key in ENTRY_CONTEXT_KEYS},
            })
            from core.services.post_exit_reentry_guard import (
                record_post_exit_1m_lock,
            )
            record_post_exit_1m_lock(
                self, symbol, side, close_reason, profit_exit_ms,
            )
            from core.gates.master_gate_funnel import record_position_close
            record_position_close(symbol, side, close_reason)
            log_level = "SUCCESS" if net_pnl >= 0 else "DANGER"
            self.log(
                f"🏁 [紙上交易] 平倉 [{side}] {symbol} @ {exec_close_price:.6g} | "
                f"淨損益: {net_pnl:+.2f} USDT ({close_reason})",
                log_level,
            )
            self.save_state()
            if self.on_trade_closed:
                try:
                    self.on_trade_closed()
                except Exception:
                    pass
            return True
        finally:
            self.closing_lock.discard(symbol)



    async def clear_channel_profit_lock(self, symbol: str) -> bool:
        if symbol not in self.positions or symbol in self.closing_lock:
            return False
        pos = self.positions[symbol]
        meta = self.position_meta.setdefault(symbol, {})
        if not meta.get("channel_cross_lock"):
            return False
        restored = float(meta.get("channel_pre_lock_sl") or pos.get("initial_sl") or meta.get("initial_sl") or 0.0)
        for source in (pos, meta):
            source["sl"] = restored
            source["is_breakeven_moved"] = False
            source.pop("channel_cross_lock", None)
            source.pop("channel_pre_lock_sl", None)
        self.save_state()
        return True

    async def trail_stop_loss(
        self, symbol: str, new_sl_price: float, mark_profit_locked: bool = True
    ) -> bool:
        """移動停損：只往有利方向移動，呼叫端負責確認 new_sl_price
        已經比目前SL更好。mark_profit_locked 預設True（真正的移動停利，
        止損已經鎖到保本以上）；軟性警訊收緊止損只是把止損往進場價方向
        拉近、不保證已經是正的，呼叫時要傳 mark_profit_locked=False，
        否則會誤標記is_breakeven_moved，導致平倉原因誤顯示「移動止利」，
        還會讓5m出場防線誤判成「已經保護過」而提早放行。"""
        if symbol not in self.positions or symbol in self.closing_lock:
            return False
        pos = self.positions[symbol]
        from core.services.math_execution_gate import is_entry_bar
        frame_provider = getattr(self, "channel_exit_frame_provider", None)
        entry_frame = frame_provider(symbol) if callable(frame_provider) else None
        if is_entry_bar(pos, entry_frame):
            self.log(f"🛡️ {symbol} 開倉當根禁止收緊止損線", "WARNING")
            return False
        meta = self.position_meta.setdefault(symbol, {})
        if pos.get("no_rigid_sl") or meta.get("no_rigid_sl"):
            self.log(f"🛡️ {symbol} 方案 B 無硬止損模式：禁止修改或移動止損線！", "INFO")
            return False
        current_sl = float(pos.get("sl") or meta.get("sl") or 0.0)
        if not math.isfinite(new_sl_price) or new_sl_price <= 0:
            return False
        if current_sl > 0 and ((pos["side"] == "LONG" and new_sl_price <= current_sl)
                               or (pos["side"] == "SHORT" and new_sl_price >= current_sl)):
            return False
        tp_price = float(pos.get("tp") or meta.get("tp") or 0.0)
        if tp_price > 0:
            try:
                validate_sl_tp_pair(
                    float(pos.get("entry_price") or meta.get("entry_price") or 0.0),
                    pos["side"], new_sl_price, tp_price, allow_profit_lock=True,
                )
            except ValueError:
                self.log(
                    f"🛑 {symbol} 移動止損更新失敗：SL/TP 方向或風報比不合法，忽略更新（SL={new_sl_price}，TP={tp_price}）",
                    "WARNING",
                )
                return False
        pos["sl"] = new_sl_price
        meta["sl"] = new_sl_price
        if mark_profit_locked:
            pos["is_breakeven_moved"] = True
            meta["is_breakeven_moved"] = True
        self.save_state()
        return True

    async def update_positions(self, ticker_prices: Dict[str, float]) -> float:
        from core.services.exits.staged_risk_service import refresh_staged_runtimes
        await refresh_staged_runtimes(self)
        self._check_daily_reset()
        total_unrealized = 0.0
        now_ts = time.time()
        # 即使目前沒有持倉，也要保留最新價供 Post-Only 掛單判斷是否觸價。
        for symbol, price in ticker_prices.items():
            if price is not None:
                self.latest_prices[str(symbol)] = float(price)

        from core.config import DRY_RUN, TRADING_ENABLED
        if DRY_RUN or not TRADING_ENABLED:
            # 純數值更新，嚴禁在行情輪詢中觸發任何平倉
            for symbol, pos in list(self.positions.items()):
                curr_p = (
                    ticker_prices.get(symbol)
                    or ticker_prices.get(f"{symbol}:USDT")
                    or ticker_prices.get(symbol.replace("/USDT", ""))
                )
                if curr_p is None:
                    continue
                curr_p = float(curr_p)
                side = pos["side"]
                sign = 1 if side == "LONG" else -1
                entry_p = float(pos["entry_price"])
                unrealized = (curr_p - entry_p) * float(pos["qty"]) * sign
                pos.update(mark_price=curr_p, unrealized_pnl=unrealized)
                total_unrealized += unrealized
            self.unrealized_pnl = total_unrealized
            self.save_state()
            return total_unrealized

        for symbol, pos in list(self.positions.items()):
            if staged_enabled(pos, self.position_meta.get(symbol, {})):
                # Keep account valuation; only exit ownership changes.
                staged_price = (ticker_prices.get(symbol) or ticker_prices.get(f"{symbol}:USDT")
                                or ticker_prices.get(symbol.replace("/USDT", "")))
                if staged_price is not None:
                    sign = 1 if pos["side"] == "LONG" else -1
                    pnl = sign * (float(staged_price) - float(pos["entry_price"])) * float(pos["qty"])
                    pos["unrealized_pnl"] = pnl
                    total_unrealized += pnl
                continue
            curr_p = (
                ticker_prices.get(symbol)
                or ticker_prices.get(f"{symbol}:USDT")
                or ticker_prices.get(symbol.replace("/USDT", ""))
            )
            if curr_p is None:
                continue
            curr_p = float(curr_p)
            side = pos["side"]
            sign = 1 if side == "LONG" else -1
            entry_p = float(pos["entry_price"])
            unrealized = (curr_p - entry_p) * float(pos["qty"]) * sign
            pos.update(mark_price=curr_p, unrealized_pnl=unrealized)
            total_unrealized += unrealized

            from core.services.lobster_5m_policy import lobster_5m_policy_enabled
            lobster_policy = lobster_5m_policy_enabled(symbol)
            # 純數值更新最高利潤紀錄，嚴禁在此觸發任何平倉
            meta = self.position_meta.setdefault(symbol, {})
            highest_pnl = 0.0
            if not lobster_policy:
                pnl_pct = (curr_p - entry_p) / entry_p * sign if entry_p > 0 else 0.0
                highest_pnl = float(meta.get("highest_pnl_pct", pnl_pct) or pnl_pct)
                if pnl_pct > highest_pnl:
                    meta["highest_pnl_pct"] = pnl_pct
                    pos["peak_roe"] = pnl_pct
            position_atr = max(float(pos.get("atr") or meta.get("atr") or 0.0), entry_p * 1e-12)
            failure_buffer = max(position_atr * PIVOT_FAILURE_BUFFER_ATR, entry_p * PIVOT_FAILURE_MIN_PCT)
            signal_low = float(pos.get("signal_low") or meta.get("signal_low") or entry_p)
            signal_high = float(pos.get("signal_high") or meta.get("signal_high") or entry_p)
            failure_level = signal_low - failure_buffer if side == "LONG" else signal_high + failure_buffer
            structure_failed = curr_p <= failure_level if side == "LONG" else curr_p >= failure_level
            price_window = self._rapid_drop_window.setdefault(symbol, [])
            price_window.append((now_ts, curr_p))
            window_cutoff = now_ts - RAPID_ADVERSE_SPEED_WINDOW_SEC
            while len(price_window) > 1 and price_window[0][0] < window_cutoff:
                price_window.pop(0)
            window_price = float(price_window[0][1])
            speed_adverse_pct = (
                (window_price - curr_p) / window_price
                if side == "LONG" else (curr_p - window_price) / window_price
            )
            entry_adverse_pct = (
                (entry_p - curr_p) / entry_p
                if side == "LONG" else (curr_p - entry_p) / entry_p
            )
            is_channel_swing = str(
                pos.get("entry_mode") or meta.get("entry_mode") or ""
            ).upper() == "CHANNEL_SWING"
            is_pivot_turn = str(
                pos.get("entry_mode") or meta.get("entry_mode") or ""
            ).upper() == "PIVOT_TURN"

            # 8006 LOBSTER exits do not use percentage peak tracking or trailing locks.
            if lobster_policy:
                for source in (pos, meta):
                    source.update(
                        sl=0.0, stop_loss=0.0, stop_loss_price=0.0,
                        atr_sl=0.0, initial_sl=0.0, initial_risk=0.0,
                    )
                pos["sl"] = meta["sl"] = 0.0
                pos["tp"] = meta["tp"] = 0.0
                for key in (
                    "partial_tp_done", "partial_tp_reason", "partial_tp_closed_qty",
                    "profit_lock_floor", "profit_lock_usdt_armed",
                    "net_roi_profit_lock_state", "staged_profit_lock_state",
                    "fixed_profit_lock_ladder", "profit_lock_display_sl",
                    "trailing_stop_price", "is_breakeven_moved",
                    "profit_bank_armed", "limit_tp1_price", "limit_tp1_filled",
                    "peak_roe", "peak_pnl_pct", "highest_pnl_pct",
                ):
                    pos.pop(key, None)
                    meta.pop(key, None)
                if await enforce_hard_stop(self, symbol, curr_p):
                    continue
                continue

            # ----------------------------------------------------------------
            # 📌 0.8 ATR 移保本 觸發檢測
            # ----------------------------------------------------------------
            be_target = float(meta.get("breakeven_trigger_price", 0.0))
            if be_target > 0 and not meta.get("is_breakeven_moved", False):
                if (side == "LONG" and curr_p >= be_target) or (side == "SHORT" and curr_p <= be_target):
                    # 計算開倉成本價 + 交易手續費作為新的保本 SL
                    fee_buffer = entry_p * TAKER_FEE_RATE * 2.5 # 粗略抓手續費+滑點
                    new_sl = entry_p + fee_buffer if side == "LONG" else entry_p - fee_buffer
                    
                    pos["sl"] = new_sl
                    meta["sl"] = new_sl
                    pos["is_breakeven_moved"] = True
                    meta["is_breakeven_moved"] = True
                    self.log(f"🛡️ [0.8 ATR 移保本] {symbol} {side} 浮盈達標，止損已上調至保本位 {new_sl:.8g}", "INFO")
                    self.save_state()

            # ----------------------------------------------------------------
            # 📌 50% Limit TP1 觸發檢測
            tp1_target = float(meta.get("limit_tp1_price", 0.0))
            if tp1_target > 0 and not meta.get("limit_tp1_filled", False):
                if (side == "LONG" and curr_p >= tp1_target) or (side == "SHORT" and curr_p <= tp1_target):
                    # Restored TP1 state must use the same final Trend Lock
                    # boundary as every other automated partial close.
                    if await self.partial_close_position(
                        symbol, curr_p, "TAKE_PROFIT_50PCT", fraction=0.5,
                    ):
                        meta["limit_tp1_filled"] = True
                        pos = self.positions.get(symbol)
                        if pos is None:
                            continue
                        pos["is_half_closed"] = True
                        pos["sl"] = float(pos.get("initial_sl") or pos.get("sl") or 0.0)
                        meta["sl"] = pos["sl"]
                        self.save_state()
                    
                    self.log(f"🛡️ [移保本] {symbol} {side} 剩餘 50% 倉位止損已上調至開倉價 {pos['entry_price']:.8g}", "INFO")
                    self.save_state()
                    
                    # 更新未實現損益後進入下一輪
                    unrealized = (curr_p - entry_p) * float(pos["qty"]) * (1 if side == "LONG" else -1)
                    pos.update(mark_price=curr_p, unrealized_pnl=unrealized)
                    total_unrealized += unrealized
                    continue

            # ================================================================
            # 🛡️ 緊急斷路器（僅適用非 CHANNEL_SWING 模式；CHANNEL_SWING 順勢持倉嚴格由 ExitGate 真峰谷審查）
            # ================================================================
            if position_atr > 0 and not is_channel_swing:
                # 防線二：KC 中軌結構性破壞
                if PIVOT_TURN_KC_MIDDLE_EXIT:
                    entry_kc_mid = float(pos.get("entry_kc_middle") or meta.get("entry_kc_middle") or 0.0)
                    kc_middle_broken = (
                        entry_kc_mid > 0
                        and ((side == "LONG" and curr_p < entry_kc_mid)
                             or (side == "SHORT" and curr_p > entry_kc_mid))
                    )
                else:
                    kc_middle_broken = False

                # 防線一：追蹤最大逆向偏移（代理大陰線／大陽線判斷）
                pivot_worst = float(meta.get("pivot_worst_price") or curr_p)
                if side == "LONG":
                    pivot_worst = min(pivot_worst, curr_p)
                else:
                    pivot_worst = max(pivot_worst, curr_p)
                meta["pivot_worst_price"] = pivot_worst
                adverse_move = abs(entry_p - pivot_worst)
                counter_body_triggered = adverse_move > position_atr * PIVOT_TURN_COUNTER_BODY_ATR

                pivot_emergency_reason = (
                    f"急速反向 {adverse_move/position_atr:.1f}ATR(>{PIVOT_TURN_COUNTER_BODY_ATR}ATR)" if counter_body_triggered
                    else None
                )

                if pivot_emergency_reason:
                    self._rapid_drop_cooldown[symbol] = now_ts
                    self.log(
                        f"🚨 [緊急斷路器] {symbol} {side} {pivot_emergency_reason}，強制市價平倉！",
                        "DANGER",
                    )
                    await self.close_position(
                        symbol, curr_p,
                        f"緊急斷路:{pivot_emergency_reason}",
                        is_manual=True,
                    )
                    continue

            # Channel Swing ignores ticker-only exits; retain the emergency
            # guard for the other pivot modes with their original thresholds.
            rapid_adverse_triggered = bool(
                structure_failed
                or speed_adverse_pct >= RAPID_ADVERSE_SPEED_PCT
                or entry_adverse_pct >= RAPID_ADVERSE_DROP_PCT
            )
            if (
                CONTINUOUS_PIVOT_ONLY and not is_channel_swing
                and ENABLE_RAPID_ADVERSE_DROP
                and side in ("LONG", "SHORT")
                and rapid_adverse_triggered
            ):
                self._rapid_drop_cooldown[symbol] = now_ts
                stop_kind = (
                    "pivot structure failed"
                    if structure_failed
                    else f"speed {speed_adverse_pct:.2%} in {RAPID_ADVERSE_SPEED_WINDOW_SEC:.0f}s"
                    if speed_adverse_pct >= RAPID_ADVERSE_SPEED_PCT
                    else f"entry loss {entry_adverse_pct:.2%}"
                )
                self.log(
                    f"[Pivot emergency stop] {symbol} {stop_kind}; market-close {side.lower()}",
                    "DANGER",
                )
                await self.close_position(
                    symbol, curr_p,
                    f"Pivot emergency stop ({stop_kind})",
                    is_manual=True,
                )
                continue
            # Migrate positions opened before MomentumCross received an
            # explicit trend profile. Those records were stored as BOUNCE
            # with no room/target and hit the very tight bounce guard.
            entry_mode = pos.get("entry_mode") or meta.get("entry_mode")
            profit_profile = pos.get("profit_profile") or meta.get("profit_profile")
            bounce_target = float(
                pos.get("bounce_target_pct") or meta.get("bounce_target_pct") or 0.0
            )
            if (
                entry_mode == "MOMENTUM_CROSS"
                and profit_profile in (None, "BOUNCE")
                and bounce_target <= 0
            ):
                profit_profile = "TREND_EXTENSION"
                pos["profit_profile"] = profit_profile
                meta["profit_profile"] = profit_profile

            pnl_pct = (curr_p - entry_p) / entry_p if side == "LONG" else (entry_p - curr_p) / entry_p
            unrealized = (curr_p - entry_p) * pos["qty"] if side == "LONG" else (entry_p - curr_p) * pos["qty"]
            pos["mark_price"] = curr_p
            pos["unrealized_pnl"] = unrealized
            if "highest_pnl_pct" not in meta:
                meta["highest_pnl_pct"] = pnl_pct
            highest_pnl = meta["highest_pnl_pct"]
            if pnl_pct > highest_pnl:
                highest_pnl = pnl_pct
                meta["highest_pnl_pct"] = highest_pnl
                meta["peak_profit_updated_at"] = now_ts
            if "peak_profit_updated_at" not in meta:
                meta["peak_profit_updated_at"] = pos.get("open_timestamp") or now_ts

            # 歷史最高浮盈追蹤（平倉決策統一由 ExitGate 階梯鎖利裁決）
            max_unrealized = max(float(meta.get("max_unrealized_pnl", unrealized)), unrealized)
            meta["max_unrealized_pnl"] = max_unrealized

            if POSITION_HARD_STOPS_ENABLED and await enforce_hard_stop(self, symbol, curr_p):
                continue
            if is_channel_swing or pos.get("atr_protection_version") in (1, 2):
                if await enforce_atr_protection(self, symbol, curr_p):
                    continue
                pos["peak_pnl_pct"] = highest_pnl
                total_unrealized += unrealized
                continue
            if CONTINUOUS_PIVOT_ONLY or pos.get("no_rigid_sl") or meta.get("no_rigid_sl"):
                pos["sl"] = meta["sl"] = 0.0
                pos["tp"] = meta["tp"] = 0.0
                pos["peak_pnl_pct"] = highest_pnl
                total_unrealized += unrealized
                continue

            current_sl = float(pos.get("sl") or meta.get("sl") or 0.0)
            profit_lock_updated_this_cycle = False

            exhaustion_grace = (
                entry_mode in ("EXHAUSTION_SNIPER", "PIVOT_TURN")
                and now_ts - float(pos.get("open_timestamp") or now_ts) < EXHAUSTION_SNIPER_GRACE_SEC
            )
            if exhaustion_grace:
                stop_hit = (
                    current_sl > 0
                    and ((side == "LONG" and curr_p <= current_sl)
                         or (side == "SHORT" and curr_p >= current_sl))
                )
                profit_stop_armed = bool(
                    pos.get("is_breakeven_moved")
                    or meta.get("is_breakeven_moved")
                    or pos.get("profit_lock_usdt_armed")
                    or meta.get("profit_lock_usdt_armed")
                    or pos.get("profit_bank_armed")
                    or meta.get("profit_bank_armed")
                    or pos.get("fixed_profit_lock_ladder")
                    or meta.get("fixed_profit_lock_ladder")
                )
                if stop_hit and (POSITION_HARD_STOPS_ENABLED or profit_stop_armed):
                    await self.close_position(symbol, current_sl, "觸發止損 (Stop-Loss)")
                    continue
                pos["peak_pnl_pct"] = highest_pnl
                total_unrealized += unrealized
                continue

            wave_regime = str(
                pos.get("wave_regime") or meta.get("wave_regime") or ""
            ).upper()
            is_structure_exit_mode = wave_regime in ("RANGE", "TREND")

            # 所有倉位持續記錄最高淨利；KC內 RANGE／TREND 不設 U 階梯，
            # 只在正式峰谷出現後使用固定回吐1U保護。
            if ENABLE_PROFIT_LOCK_USDT:
                qty = float(pos.get("qty") or meta.get("qty") or 0.0)
                notional_value = qty * entry_p
                unrealized_usdt = pnl_pct * notional_value
                margin_usdt = float(pos.get("margin") or meta.get("margin") or 0.0)
                lock_scale = get_profit_lock_scale(margin_usdt)
                peak_usdt_key = "profit_lock_peak_usdt"
                previous_peak_usdt = float(meta.get(peak_usdt_key) or 0.0)
                peak_usdt = max(previous_peak_usdt, unrealized_usdt)
                if peak_usdt > previous_peak_usdt:
                    meta[peak_usdt_key] = peak_usdt

                round_trip_fee = notional_value * TAKER_FEE_RATE * 2.0
                minimum_profit_floor = max(
                    PROFIT_LOCK_FLOOR_USDT * lock_scale,
                    round_trip_fee * PROFIT_LOCK_FEE_MULTIPLIER,
                )
                trailing_gap_usdt = get_profit_lock_giveback_usdt(
                    peak_usdt, margin_usdt
                )
                outer_run_giveback_usdt = get_outer_run_net_giveback_usdt(
                    margin_usdt
                )
                estimated_net_usdt = (
                    unrealized_usdt - round_trip_fee
                    - notional_value * SLIPPAGE_PCT
                )
                peak_net_key = "outer_run_peak_net_usdt"
                previous_peak_net = float(meta.get(peak_net_key) or estimated_net_usdt)
                peak_net_usdt = max(previous_peak_net, estimated_net_usdt)
                meta[peak_net_key] = peak_net_usdt
                outer_run_active = bool(
                    pos.get("outer_run_active") or meta.get("outer_run_active")
                )
                outer_run_protect = bool(
                    not is_structure_exit_mode
                    and outer_run_active
                    and (
                        pos.get("outer_run_pivot_protect_armed")
                        or meta.get("outer_run_pivot_protect_armed")
                    )
                )
                kc_structure_protect = False
                if (
                    (outer_run_protect or kc_structure_protect)
                    and peak_net_usdt > 0.0
                    and peak_net_usdt - estimated_net_usdt >= outer_run_giveback_usdt
                ):
                    protect_scope = "OUTER_RUN" if outer_run_protect else "KC峰谷後"
                    closed = await self.close_position(
                        symbol, curr_p,
                        f"{protect_scope}最高淨利回吐{outer_run_giveback_usdt:.2f}U保護平倉",
                        is_manual=True,
                    )
                    if closed:
                        continue
                position_atr = float(meta.get("atr") or pos.get("atr") or 0.0)
                if position_atr > 0 and qty > 0 and entry_p > 0:
                    current_atr_profit = (curr_p - entry_p) / position_atr if side == "LONG" else (entry_p - curr_p) / position_atr
                    peak_atr_key = "profit_lock_peak_atr"
                    previous_peak_atr = float(meta.get(peak_atr_key) or 0.0)
                    peak_atr = max(previous_peak_atr, current_atr_profit)
                    if peak_atr > previous_peak_atr:
                        meta[peak_atr_key] = peak_atr
                        
                    activation_peak_atr = 0.7
                    ladder_step_atr = 0.7
                    
                    if peak_atr + 1e-9 >= activation_peak_atr:
                        completed_steps = math.floor((peak_atr - activation_peak_atr) / ladder_step_atr + 1e-9)
                        
                        locked_atr = completed_steps * ladder_step_atr
                        step_floor_price_move = (minimum_profit_floor / max(qty, 1e-12)) + (locked_atr * position_atr)
                        
                        if side == "LONG":
                            floor_sl = entry_p + step_floor_price_move
                        else:
                            floor_sl = entry_p - step_floor_price_move
                            
                        current_sl = float(pos.get("sl") or meta.get("sl") or 0.0)
                        improves_atr = (
                            floor_sl > current_sl + entry_p * 1e-12 if side == "LONG"
                            else current_sl <= 0 or floor_sl < current_sl - entry_p * 1e-12
                        )
                        
                        if improves_atr:
                            pos["sl"] = floor_sl
                            meta["sl"] = floor_sl
                            pos["profit_lock_display_sl"] = floor_sl
                            pos["is_breakeven_moved"] = True
                            meta["is_breakeven_moved"] = True
                            pos["profit_lock_atr_armed"] = True
                            meta["profit_lock_atr_armed"] = True
                            mode = f"{ladder_step_atr:g}ATR_LADDER"
                            pos["profit_lock_mode"] = mode
                            meta["profit_lock_mode"] = mode
                            profit_lock_updated_this_cycle = True
                            
                            self.log(
                                f"🔐 [動態ATR鎖利] {symbol} 峰值 {peak_atr:.2f} ATR "
                                f"→ 已鎖 {locked_atr:.2f} ATR (保護線 {floor_sl:.6g})",
                                "SUCCESS"
                            )

            # 非連續策略保留舊固定百分比保護；KC內與 OUTER_RUN 不使用此線。
            if (
                ENABLE_FIXED_PROFIT_LOCK_PCT
                and not is_structure_exit_mode
                and bool(pos.get("outer_run_active") or meta.get("outer_run_active"))
                and FIXED_PROFIT_LOCK_TRIGGER_PCT > 0
                and highest_pnl + 1e-12 >= FIXED_PROFIT_LOCK_TRIGGER_PCT
                and entry_p > 0
            ):
                floor_sl_pct = entry_p * (
                    1.0 + FIXED_PROFIT_LOCK_FLOOR_PCT
                    if side == "LONG" else 1.0 - FIXED_PROFIT_LOCK_FLOOR_PCT
                )
                improves_pct = (
                    floor_sl_pct > current_sl + entry_p * 1e-12
                    if side == "LONG"
                    else current_sl <= 0.0 or floor_sl_pct < current_sl - entry_p * 1e-12
                )
                if improves_pct and await self.trail_stop_loss(
                    symbol, floor_sl_pct, mark_profit_locked=True
                ):
                    current_sl = floor_sl_pct
                    profit_lock_updated_this_cycle = True
                    pos["fixed_profit_lock_pct_armed"] = True
                    meta["fixed_profit_lock_pct_armed"] = True
                    self.log(
                        f"🔐 [固定鎖利] {symbol} 無槓桿峰值 {highest_pnl:.3%}，"
                        f"已鎖定 {FIXED_PROFIT_LOCK_FLOOR_PCT:.3%}，"
                        f"保護線 {floor_sl_pct:.6g}",
                        "SUCCESS",
                    )

            # 連續模式啟用外軌專用退出後，帳戶層固定止損只保留數值供顯示，不執行。
            wave_regime = str(pos.get("wave_regime") or meta.get("wave_regime") or "").upper()
            if wave_regime in ("RANGE", "TREND"):
                outer_run_profit_lock_hold = bool(
                    (pos.get("outer_run_active") or meta.get("outer_run_active"))
                    and (pos.get("is_breakeven_moved") or meta.get("is_breakeven_moved"))
                )
                is_u_ladder_armed = bool(
                    pos.get("profit_lock_usdt_armed") or meta.get("profit_lock_usdt_armed")
                )
                stop_hit = (
                    current_sl > 0
                    and ((side == "LONG" and curr_p <= current_sl)
                         or (side == "SHORT" and curr_p >= current_sl))
                )
                profit_stop_armed = bool(
                    pos.get("is_breakeven_moved")
                    or meta.get("is_breakeven_moved")
                    or pos.get("profit_bank_armed")
                    or meta.get("profit_bank_armed")
                    or pos.get("fixed_profit_lock_ladder")
                    or meta.get("fixed_profit_lock_ladder")
                )
                if (
                    stop_hit
                    and (POSITION_HARD_STOPS_ENABLED or is_u_ladder_armed or profit_stop_armed)
                    and (
                        is_u_ladder_armed
                        or not outer_run_profit_lock_hold and not CONTINUOUS_OUTER_RAIL_EXIT_ONLY
                    )
                ):
                    await self.close_position(symbol, current_sl, "觸發階梯鎖利/止損 (Ladder Lock/Stop-Loss)")
                    continue
                pos["peak_pnl_pct"] = highest_pnl
                total_unrealized += unrealized
                continue

            # 唯一獲利出場：峰值每達一個 0.2%% 階梯，鎖利線同步上移。
            # 例：峰值 +0.2%% → 鎖 +0.2%%；+0.4%% → 鎖 +0.4%%。
            if (
                ENABLE_FIXED_PROFIT_LOCK_LADDER
                and FIXED_PROFIT_LOCK_LADDER_STEP_PCT > 0
                and FIXED_PROFIT_LOCK_LADDER_FIRST_PCT > 0
                and entry_p > 0
            ):
                completed_steps = math.floor(
                    max(0.0, highest_pnl - FIXED_PROFIT_LOCK_LADDER_FIRST_PCT)
                    / FIXED_PROFIT_LOCK_LADDER_STEP_PCT + 1e-12
                )
                lock_pct = (
                    FIXED_PROFIT_LOCK_LADDER_FIRST_PCT
                    + completed_steps * FIXED_PROFIT_LOCK_LADDER_STEP_PCT
                    if highest_pnl + 1e-12 >= FIXED_PROFIT_LOCK_LADDER_FIRST_PCT
                    else 0.0
                )
                if lock_pct > 0:
                    ladder_sl = entry_p * (1.0 + lock_pct if side == "LONG" else 1.0 - lock_pct)
                    improves = (
                        ladder_sl > current_sl + entry_p * 1e-12 if side == "LONG"
                        else current_sl <= 0.0 or ladder_sl < current_sl - entry_p * 1e-12
                    )
                    if improves:
                        await self.trail_stop_loss(symbol, ladder_sl, mark_profit_locked=True)
                        current_sl = ladder_sl
                        profit_lock_updated_this_cycle = True
                        meta["fixed_profit_lock_ladder"] = True
                        meta["fixed_profit_lock_pct"] = lock_pct
                        self.log(
                            f"🔐 [固定階梯鎖利] {symbol} 峰值 {highest_pnl:.2%} → 鎖利 {lock_pct:.2%}",
                            "SUCCESS",
                        )

            # 階梯式移動停利：首次至少鎖 0.25%，之後隨峰值持續上移，
            # 但保留部分回檔空間讓趨勢延伸。保護線永遠不會往回放寬。
            # 啟用 U 額回吐時，以它作為唯一移動鎖利，避免百分比保護線提前收緊。
            if (
                ENABLE_PROFIT_BANK
                and not ENABLE_PROFIT_LOCK_USDT
                and highest_pnl + 1e-12 >= PROFIT_BANK_TRIGGER_PCT
            ):
                bank_lock_pct = min(
                    max(PROFIT_BANK_LOCK_PCT, highest_pnl * get_profit_bank_capture_ratio(highest_pnl, PROFIT_BANK_CAPTURE_RATIO)),
                    max(0.0, highest_pnl - SLIPPAGE_PCT),
                )
                bank_sl = entry_p * (
                    1.0 + bank_lock_pct
                    if side == "LONG" else 1.0 - bank_lock_pct
                )
                min_step = entry_p * PROFIT_BANK_MIN_STEP_PCT
                improves = (
                    bank_sl > current_sl + min_step if side == "LONG"
                    else current_sl <= 0.0 or bank_sl < current_sl - min_step
                )
                if improves:
                    pos["sl"] = bank_sl
                    meta["sl"] = bank_sl
                    pos["is_breakeven_moved"] = True
                    meta["is_breakeven_moved"] = True
                    pos["profit_bank_armed"] = True
                    meta["profit_bank_armed"] = True
                    self.log(
                        f"📈 [階梯移動停利] {symbol} 峰值 {highest_pnl:.4%}，"
                        f"已鎖 {bank_lock_pct:.4%}，保護線上移至 {bank_sl:.6g}",
                        "SUCCESS",
                    )

            # (Duplicate ATR block removed)

            bounce_capture_ratio = float(
                pos.get("bounce_capture_ratio")
                or meta.get("bounce_capture_ratio")
                or 0.0
            )

            bounce_target_pct = float(
                pos.get("bounce_target_pct") or meta.get("bounce_target_pct") or 0.0
            )
            if meta.get("profit_profile") == "BOUNCE" and bounce_target_pct <= 0:
                profit_room_pct = float(
                    pos.get("profit_room_pct") or meta.get("profit_room_pct") or 0.0
                )
                if profit_room_pct > 0:
                    bounce_capture_ratio = get_bounce_capture_ratio(
                        int(pos.get("signal_score") or meta.get("signal_score") or 75)
                    )
                    bounce_target_pct = profit_room_pct * bounce_capture_ratio
                    pos["bounce_capture_ratio"] = bounce_capture_ratio
                    pos["bounce_target_pct"] = bounce_target_pct
                    meta["bounce_capture_ratio"] = bounce_capture_ratio
                    meta["bounce_target_pct"] = bounce_target_pct
            if (
                ENABLE_BOUNCE_TARGET_EXIT
                and meta.get("profit_profile") == "BOUNCE"
                and bounce_target_pct > 0
                and pnl_pct + 1e-12 >= bounce_target_pct
            ):
                await self.close_position(
                    symbol, curr_p, f"反彈空間{bounce_capture_ratio:.0%}目標平倉"
                )
                continue

            if (
                meta.get("profit_profile") == "BOUNCE"
                and BOUNCE_NO_FOLLOW_THROUGH_SEC > 0
                and now_ts - float(pos.get("open_timestamp") or now_ts)
                    >= BOUNCE_NO_FOLLOW_THROUGH_SEC
                and highest_pnl < BOUNCE_NO_FOLLOW_THROUGH_MIN_MFE_PCT
                and pnl_pct <= 0
            ):
                await self.close_position(symbol, curr_p, "反彈逾時未延續平倉")
                continue

            # 移動停利（百分比制，跟 USE_NATIVE_TRAILING_STOP=false 時的
            # testnet 邏輯相同——紙上帳戶沒有真實交易所可以掛原生
            # TRAILING_STOP_MARKET，統一用這一套）。逆勢承接單用更早/更低
            # 的觸發門檻，一旦有利潤就盡快接手保護（不限制往上空間，利潤
            # 持續走高一樣會繼續推移，只是啟動得比一般順勢單早）。
            configured_trigger = (
                CONTRARIAN_TRAILING_TRIGGER_PCT if meta.get("is_contrarian_bottom_buy")
                else TRAILING_TRIGGER_PCT
            )
            # 有 initial_risk 的策略單至少走到設定 R 倍數才啟動；沒有風險資料的
            # 舊單才沿用百分比門檻。止利線仍保證落在扣除成本後的安全區。
            initial_risk = float(pos.get("initial_risk") or meta.get("initial_risk") or 0.0)
            risk_pct = initial_risk / entry_p if entry_p > 0 else 0.0
            # 新單有明確 initial_risk 時，R 倍數就是唯一一致的尺度。
            # 若再和固定百分比取 max，窄止損單雖已在 1.5R 分批止盈，
            # 剩餘部位卻可能尚未啟動 trailing，最後又回到原始 -1R 止損。
            trailing_trigger = (
                risk_pct * TRAILING_TRIGGER_R_MULT
                if risk_pct > 0 else configured_trigger
            )
            base_callback = (
                max(TRAILING_CALLBACK_PCT, risk_pct * TRAILING_CALLBACK_R_MULT)
                if risk_pct > 0 else TRAILING_CALLBACK_PCT
            )
            # 動態縮小回吐幅度：利潤越高，回吐幅度越小
            # 如果利潤達到 0.5%，回吐縮小為原來的 80%
            # 如果利潤達到 1.0%，回吐縮小為原來的 50%
            # 如果利潤達到 2.0% 以上，回吐縮小為原來的 30%
            if highest_pnl >= 0.02:
                trailing_callback = base_callback * 0.3
            elif highest_pnl >= 0.01:
                trailing_callback = base_callback * 0.5
            elif highest_pnl >= 0.005:
                trailing_callback = base_callback * 0.8
            else:
                trailing_callback = base_callback

            # 正式 1.5R 移動停利之前的早期保護層。曾有小幅有效浮盈後若
            # 明顯回吐，先在成本上方附近退出，避免 +0.3% 一路退成完整 -1R。
            # 費用與預估滑點是最低門檻，確保保護價不設定在必然淨虧處。
            round_trip_cost_pct = 2 * TAKER_FEE_RATE + SLIPPAGE_PCT
            is_bounce = meta.get("profit_profile") == "BOUNCE"
            early_guard_trigger = max(
                BOUNCE_EARLY_PROFIT_GUARD_TRIGGER_PCT
                if is_bounce else EARLY_PROFIT_GUARD_TRIGGER_PCT,
                round_trip_cost_pct,
            )
            early_guard_exit = max(
                BOUNCE_EARLY_PROFIT_GUARD_EXIT_PCT
                if is_bounce else EARLY_PROFIT_GUARD_EXIT_PCT,
                round_trip_cost_pct,
            )
            is_trend_extension = meta.get("profit_profile") == "TREND_EXTENSION"
            if is_trend_extension:
                early_guard_trigger = max(TREND_EXTENSION_GUARD_TRIGGER_PCT, round_trip_cost_pct)
                early_guard_exit = max(
                    TREND_EXTENSION_GUARD_EXIT_PCT,
                    round_trip_cost_pct,
                    highest_pnl * TREND_EXTENSION_MIN_CAPTURE_RATIO,
                )
                trailing_trigger = max(trailing_trigger, early_guard_trigger)
                meta["dynamic_profit_floor_pct"] = early_guard_exit
                pos["dynamic_profit_floor_pct"] = early_guard_exit
            if (
                ENABLE_EARLY_PROFIT_GUARD
                and not ENABLE_PROFIT_LOCK_USDT
                and highest_pnl >= early_guard_trigger
                and (is_trend_extension or highest_pnl < trailing_trigger)
                and not meta.get("early_profit_guard_armed")
            ):
                guard_price = entry_p * (
                    1.0 + early_guard_exit if side == "LONG" else 1.0 - early_guard_exit
                )
                meta["early_profit_guard_armed"] = True
                meta["early_profit_guard_price"] = guard_price
                pos["early_profit_guard_price"] = guard_price
                self.log(
                    f"🛡️ [早期獲利保護] {symbol} 峰值 {highest_pnl:.4%} 已達"
                    f" {early_guard_trigger:.4%}，立即設定保護價 {guard_price:.6g}"
                    f"（回吐至 {early_guard_exit:.4%} 離場）",
                    "SUCCESS",
                )
            if (
                ENABLE_EARLY_PROFIT_GUARD
                and not ENABLE_PROFIT_LOCK_USDT
                and meta.get("early_profit_guard_armed")
                and (is_trend_extension or highest_pnl < trailing_trigger)
                and pnl_pct <= early_guard_exit
            ):
                close_reason = (
                    "趨勢延伸峰值保護平倉" if is_trend_extension
                    else "早期獲利保護回吐平倉"
                )
                # 保護啟動當下視為已掛出 STOP；下次報價即使已跳過觸發價，
                # 也以保護價（再加平倉滑價）模擬成交，不追逐已浮虧的現價。
                guard_price = float(
                    meta.get("early_profit_guard_price")
                    or entry_p * (
                        1.0 + early_guard_exit if side == "LONG" else 1.0 - early_guard_exit
                    )
                )
                await self.close_position(symbol, guard_price, close_reason)
                continue

            if (
                ENABLE_TRAILING_STOP
                and not ENABLE_PROFIT_LOCK_USDT
                and highest_pnl >= trailing_trigger
            ):
                old_sl = pos.get("sl", 0.0)
                if side == "LONG":
                    trail_sl = entry_p * (1.0 + highest_pnl - trailing_callback)
                    npg_floor = entry_p * (1.0 + NET_PROFIT_GUARANTEE_BUFFER)
                    trail_sl = max(trail_sl, npg_floor)
                    if trail_sl > old_sl:
                        pos["sl"] = trail_sl
                        pos["is_breakeven_moved"] = True
                        meta["sl"] = trail_sl
                        meta["is_breakeven_moved"] = True
                        self.log(f"📈 [紙上交易/移動止利] {symbol} 無槓桿利潤峰值 {highest_pnl:.4%}，止利線推至 {trail_sl:.6g}（回吐 {trailing_callback:.4%} 平倉）", "SUCCESS")
                else:
                    trail_sl = entry_p * (1.0 - highest_pnl + trailing_callback)
                    npg_ceiling = entry_p * (1.0 - NET_PROFIT_GUARANTEE_BUFFER)
                    trail_sl = min(trail_sl, npg_ceiling)
                    if trail_sl < old_sl or old_sl == 0.0:
                        pos["sl"] = trail_sl
                        pos["is_breakeven_moved"] = True
                        meta["sl"] = trail_sl
                        meta["is_breakeven_moved"] = True
                        self.log(f"📉 [紙上交易/移動止利] {symbol} 無槓桿利潤峰值 {highest_pnl:.4%}，止利線推至 {trail_sl:.6g}（回吐 {trailing_callback:.4%} 平倉）", "SUCCESS")

            # 24小時時間過濾
            if ENABLE_24H_TIME_FILTER and (now_ts - pos.get("open_timestamp", now_ts)) >= 86400:
                await self.close_position(symbol, curr_p, "時間過濾 (24h 無效震盪離場)")
                continue

            # Legacy per-position loss limit; inert while account-level hard stops
            # are the only active hard-stop authority.
            margin_used = float(pos.get("margin") or 0.0)
            leverage = float(pos.get("leverage") or 1.0)
            if margin_used <= 0:
                margin_used = abs(entry_p * float(pos.get("qty") or 0.0)) / max(leverage, 1.0)
            max_margin_loss_usdt = margin_used * MAX_POSITION_MARGIN_LOSS_RATIO
            current_loss_usdt = max(0.0, -pnl_pct * margin_used * leverage)
            if (POSITION_HARD_STOPS_ENABLED and max_margin_loss_usdt > 0
                    and current_loss_usdt >= max_margin_loss_usdt):
                self.log(
                    f"🚨 [紙上交易/動態本金防線] {symbol} {side} 毛虧損 "
                    f"{current_loss_usdt:.2f}U 已達本金上限 {max_margin_loss_usdt:.2f}U "
                    f"({MAX_POSITION_MARGIN_LOSS_RATIO:.0%})，強制市價平倉",
                    "DANGER",
                )
                await self.close_position(symbol, curr_p, "動態本金最大虧損門檻觸發")
                continue

            # Retained for an explicitly re-enabled position-stop policy.
            if POSITION_HARD_STOPS_ENABLED and MAX_ACCEPTABLE_LOSS_PCT < 0:
                current_loss_pct = (curr_p - entry_p) / entry_p if side == "LONG" else (entry_p - curr_p) / entry_p
                if current_loss_pct <= MAX_ACCEPTABLE_LOSS_PCT:
                    self.log(
                        f"🚨 [紙上交易/災難止損] {symbol} {side} 虧損 {current_loss_pct:.2%} 已觸碰或超過硬防線 {MAX_ACCEPTABLE_LOSS_PCT:.2%}，強制市價平倉",
                        "DANGER"
                    )
                    await self.close_position(symbol, curr_p, "本地最大虧損門檻觸發")
                    continue

            # 獲利了結參考提醒（跟 BinanceTestnetAccount 邏輯一致）：從高點
            # 回吐超過門檻時亮警訊。警訊亮起後不是一有反彈就立刻平倉——
            # 只要浮盈還在持續往上爬，就繼續讓它跑；只有等反彈自己也開始
            # 回落（找到這次反彈的高點）時，才把握那個高點平倉，不要在
            # 反彈剛起步、還在往上時就提早出場。
            #
            # 這裡的 pnl_pct 是價格原始漲跌幅（未扣手續費/滑價），實測
            # ADA/USDT 17:01 這筆就是抓到一個只有 0.001% 的極小反彈就平倉，
            # 扣掉開平倉手續費(2×TAKER_FEE_RATE)+平倉滑價(SLIPPAGE_PCT)後
            # 實際是淨損-0.20——加上最低獲利門檻，反彈高點的獲利要先蓋過
            # 來回成本才值得把握。
            round_trip_cost_pct = 2 * TAKER_FEE_RATE + SLIPPAGE_PCT
            min_rebound_exit_pct = round_trip_cost_pct + PROFIT_ALERT_MIN_NET_PCT
            peak_pnl_pct = highest_pnl
            profit_giveback_ratio = (peak_pnl_pct - pnl_pct) / peak_pnl_pct if peak_pnl_pct > 0 else 0.0
            profit_alert = (
                peak_pnl_pct >= PROFIT_ALERT_MIN_PEAK_PCT
                and pnl_pct > min_rebound_exit_pct
                and profit_giveback_ratio >= PROFIT_ALERT_GIVEBACK_RATIO
            )
            if (
                ENABLE_PROFIT_GIVEBACK_EXIT
                and not ENABLE_PROFIT_LOCK_USDT
                and profit_alert
            ):
                # 直接於峰值回吐時平倉，避免讓獲利峰值回撤後再反彈。
                await self.close_position(symbol, curr_p, "峰值回吐平倉")
                continue

            # SL/TP 本地觸價比對（沒有真實交易所保護單，價格穿越就在
            # 這裡直接判定平倉）
            sl_price = pos.get("sl", 0.0)
            tp_price = pos.get("tp", 0.0)
            if side == "LONG":
                if tp_price > 0 and curr_p >= tp_price and not DISABLE_TAKE_PROFIT and not ENABLE_PROFIT_LOCK_USDT:
                    await self.close_position(symbol, curr_p, "觸發止盈 (Take-Profit)")
                    continue
                peak_lock_armed = bool(meta.get("profit_lock_usdt_armed"))
                long_sl_hit = curr_p < sl_price if peak_lock_armed else curr_p <= sl_price
                profit_stop_armed = bool(
                    pos.get("is_breakeven_moved")
                    or meta.get("is_breakeven_moved")
                    or pos.get("profit_lock_usdt_armed")
                    or meta.get("profit_lock_usdt_armed")
                    or pos.get("profit_bank_armed")
                    or meta.get("profit_bank_armed")
                    or pos.get("fixed_profit_lock_ladder")
                    or meta.get("fixed_profit_lock_ladder")
                )
                if (sl_price > 0 and long_sl_hit and not profit_lock_updated_this_cycle
                        and (POSITION_HARD_STOPS_ENABLED or profit_stop_armed)):
                    reason = "觸發移動止利 (Trailing Take-Profit)" if pos.get("is_breakeven_moved") else "觸發止損 (Stop-Loss)"
                    await self.close_position(symbol, sl_price, reason)
                    continue
            else:
                if tp_price > 0 and curr_p <= tp_price and not DISABLE_TAKE_PROFIT and not ENABLE_PROFIT_LOCK_USDT:
                    await self.close_position(symbol, curr_p, "觸發止盈 (Take-Profit)")
                    continue
                peak_lock_armed = bool(meta.get("profit_lock_usdt_armed"))
                short_sl_hit = curr_p > sl_price if peak_lock_armed else curr_p >= sl_price
                profit_stop_armed = bool(
                    pos.get("is_breakeven_moved")
                    or meta.get("is_breakeven_moved")
                    or pos.get("profit_lock_usdt_armed")
                    or meta.get("profit_lock_usdt_armed")
                    or pos.get("profit_bank_armed")
                    or meta.get("profit_bank_armed")
                    or pos.get("fixed_profit_lock_ladder")
                    or meta.get("fixed_profit_lock_ladder")
                )
                if (sl_price > 0 and short_sl_hit and not profit_lock_updated_this_cycle
                        and (POSITION_HARD_STOPS_ENABLED or profit_stop_armed)):
                    reason = "觸發移動止利 (Trailing Take-Profit)" if pos.get("is_breakeven_moved") else "觸發止損 (Stop-Loss)"
                    await self.close_position(symbol, sl_price, reason)
                    continue

            unrealized = (curr_p - entry_p) * pos["qty"] if side == "LONG" else (entry_p - curr_p) * pos["qty"]
            pos["mark_price"] = curr_p
            pos["unrealized_pnl"] = unrealized
            pos["peak_pnl_pct"] = peak_pnl_pct
            pos["profit_alert"] = profit_alert
            pos["sl"] = sl_price
            pos["tp"] = tp_price
            total_unrealized += unrealized

        total_unrealized = sum(
            float(position.get("unrealized_pnl") or 0.0)
            for position in self.positions.values()
        )
        self.unrealized_pnl = total_unrealized
        self.available_balance = self.get_available_balance()
        self.save_state()
        return total_unrealized
