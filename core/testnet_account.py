from core.services.exits.entry_atr_protection import initialize_atr_protection, valid_entry_atr, enforce_atr_protection
from core.services.exits.staged_risk_service import staged_enabled
from core.services.exits.hard_stop_service import (
    POSITION_HARD_STOPS_ENABLED,
    enforce_hard_stop,
)
from core.services.exits.dual_track_exit_service import DUAL_TRACK_STATE_KEYS
from core.services.exits.entry_candle_exit_lock import (
    adverse_price_loss_pct,
    current_candle_open_ms,
    entry_candle_exit_allowed,
    initialize_synced_position_state,
)
import asyncio
import copy
import json
import math
import os
import time
import ccxt.async_support as ccxt
import re
from decimal import Decimal
from datetime import datetime
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo
import pandas as pd

from core.services.exits.tiered_exit_manager import TieredExitManager, PositionDefenseState
from core.config import (
    BINANCE_API_KEY,
    BINANCE_SECRET,
    TAKER_FEE_RATE,
    SLIPPAGE_PCT,
    CLOSE_SLIPPAGE_WARN_PCT,
    MAX_DAILY_LOSS_PCT,
    MIN_OPEN_SIGNAL_SCORE,
    DEFAULT_SYMBOLS,
    ENABLE_TRAILING_STOP,
    ENABLE_EARLY_PROFIT_GUARD,
    ENABLE_PROFIT_GIVEBACK_EXIT,
    EARLY_PROFIT_GUARD_TRIGGER_PCT,
    EARLY_PROFIT_GUARD_EXIT_PCT,
    BOUNCE_EARLY_PROFIT_GUARD_TRIGGER_PCT,
    BOUNCE_EARLY_PROFIT_GUARD_EXIT_PCT,
    TRAILING_TRIGGER_PCT,
    TRAILING_CALLBACK_PCT,
    TRAILING_TRIGGER_R_MULT,
    TRAILING_CALLBACK_R_MULT,
    CONTRARIAN_TRAILING_TRIGGER_PCT,
    TRAILING_PULLBACK_PCT,
    NET_PROFIT_GUARANTEE_BUFFER,
    ENABLE_PROFIT_BANK,
    PROFIT_BANK_TRIGGER_PCT,
    PROFIT_BANK_LOCK_PCT,
    PROFIT_BANK_CAPTURE_RATIO,
    get_profit_bank_capture_ratio,
    PROFIT_BANK_MIN_STEP_PCT,
    ENABLE_FIXED_PROFIT_LOCK_PCT, FIXED_PROFIT_LOCK_TRIGGER_PCT,
    FIXED_PROFIT_LOCK_FLOOR_PCT,
    get_trailing_pullback_pct,
    PROFIT_ALERT_GIVEBACK_RATIO,
    PROFIT_ALERT_MIN_PEAK_PCT,
    get_leverage,
    get_signal_leverage,
    DISABLE_TAKE_PROFIT,
    ENABLE_EXCHANGE_INITIAL_STOP_LOSS,
    DISABLE_STOP_LOSS,
    ONLY_CLOSE_ON_PROFIT,
    ONLY_CLOSE_ON_PROFIT_MIN_NET_USDT,
    CLOSE_ON_PROFIT_MIN_PNL_TO_FEE_RATIO,
    ENABLE_24H_TIME_FILTER,
    USE_NATIVE_TRAILING_STOP,
    NATIVE_TRAILING_ATR_RATE_FACTOR,
    NATIVE_TRAILING_TIER1_CALLBACK_MIN,
    NATIVE_TRAILING_TIER1_CALLBACK_MAX,
    NATIVE_TRAILING_TIER2_CALLBACK_MIN,
    NATIVE_TRAILING_TIER2_CALLBACK_MAX,
    NATIVE_TRAILING_TIER3_CALLBACK_MIN,
    NATIVE_TRAILING_TIER3_CALLBACK_MAX,
    TRAILING_TIER1_TRIGGER_ATR_MULT,
    TRAILING_TIER2_TRIGGER_ATR_MULT,
    TRAILING_TIER3_TRIGGER_ATR_MULT,
    TRAILING_TIER2_LOCK_ATR_MULT,
    MAX_ACCEPTABLE_LOSS_PCT,
    MAX_POSITION_MARGIN_LOSS_RATIO,
    cap_stop_loss_to_margin_risk,
    MIN_SL_DISTANCE_PCT,
    STOP_LOSS_MULTIPLIER,
    ENABLE_DCA_LIMIT,
    DCA_STAGE_DEPTHS,
    get_bounce_capture_ratio,
    BOUNCE_NO_FOLLOW_THROUGH_SEC,
    BOUNCE_NO_FOLLOW_THROUGH_MIN_MFE_PCT,
    ENABLE_RAPID_ADVERSE_DROP,
    RAPID_ADVERSE_DROP_PCT,
    RAPID_DROP_COOLDOWN_SEC,
    ENABLE_FIXED_PROFIT_LOCK_LADDER,
    FIXED_PROFIT_LOCK_LADDER_STEP_PCT,
    FIXED_PROFIT_LOCK_LADDER_FIRST_PCT,
    ENABLE_PROFIT_LOCK_USDT,
    OUTER_RUN_NET_GIVEBACK_USDT,
    ENABLE_BOUNCE_TARGET_EXIT,
    EXHAUSTION_SNIPER_GRACE_SEC, EXHAUSTION_SNIPER_STOP_LOSS_PCT,
    MIN_HOLD_SEC_FOR_STRATEGY_EXIT,
)
from core.strategy import compute_sl_tp_distance, validate_sl_tp_pair
from core.notifier import notify_email
from core.symbol_aliases import to_binance_usdm_symbol


DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
STATE_FILE = os.path.join(DATA_DIR, "testnet_account.json")
TAIPEI_TZ = ZoneInfo("Asia/Taipei")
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
    "btc_regime_at_entry", "btc_direction_1h_at_entry", "btc_score_penalty",
    "btc_allocation_factor", "btc_pre_penalty_score",
    "raw_signal_score", "btc_adjusted_score", "history_adjusted_score",
    "history_score_multiplier", "pullback_confirmation_score", "entry_mode",
    "is_contrarian_bottom_buy", "initial_sl", "initial_risk", "entry_atr", "entry_snapshot", "atr_sl", "atr_tp", "atr_protection_version", "chandelier_state", "ratchet_floor", "channel_peak_abnormal",
    "signal_candle_low", "signal_candle_high",
    "channel_turn_low", "channel_turn_high",
    "profit_profile", "profit_room_pct",
    "bounce_capture_ratio", "bounce_target_pct",
    "structured_net_rr", "high_readiness_low_room",
    "low_room_allocation_factor",
    "dca_stage", "dca_base_price", "dca_original_amount", "wave_regime",
    "channel_entry_profile", "channel_entry_profile_basis",
    "profit_lock_usdt_v2",
    "profit_lock_tier1_start_usdt", "profit_lock_tier1_floor_usdt",
    "entry_source",
    "entry_method_authority", "entry_method_signal", "entry_method_bar_id",
    "entry_method_event_id", "entry_method_last_exit_timestamp",
    "entry_kline_open_time",
)


def _confirmed_market_entry_fill(order: dict, requested_qty: float) -> Optional[float]:
    """Return the terminal, exchange-confirmed fill quantity or None."""
    terminal = {"closed", "filled", "canceled", "cancelled", "expired", "rejected"}
    try:
        status = str(order.get("status") or "").lower()
        filled = float(order.get("filled") or 0.0)
        requested = float(order.get("amount") or requested_qty)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    if (
        status not in terminal
        or not math.isfinite(filled)
        or not math.isfinite(requested)
        or filled <= 0
        or requested <= 0
        or filled > requested
    ):
        return None
    return filled


def _is_trend_lock_managed(position: dict, meta: dict) -> bool:
    mode = str(position.get("entry_mode") or meta.get("entry_mode") or "").upper()
    return bool(
        position.get("managed_by_bot") or meta.get("managed_by_bot")
        or position.get("trend_lock_managed") or meta.get("trend_lock_managed")
        or position.get("trend_lock_state") or meta.get("trend_lock_state")
        or mode in {"CHANNEL_SWING", "UNIFIED_PIPELINE", "WILD_SWING"}
        or meta.get("source") == "UNIFIED_PIPELINE"
    )


def get_taipei_now_str(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.now(TAIPEI_TZ).strftime(fmt)


def get_taipei_time_short() -> str:
    return datetime.now(TAIPEI_TZ).strftime("%H:%M:%S")


class BinanceTestnetAccount:
    """Binance USDM legacy testnet execution account.

    Public market data remains on the production public endpoint. Only account,
    position and order calls use the authenticated testnet exchange passed in by
    the engine.
    """

    def __init__(self, exchange, state_file: Optional[str] = None):
        # State path DI: None keeps the production default (module STATE_FILE).
        self._state_file = state_file
        self.exchange = exchange
        self._trend_lock_native_exit_cleanup_complete = False
        
        # ==================================================
        # [MASTER_BREAKER] 物理總電閘：強制攔截違規送單
        # ==================================================
        if hasattr(self.exchange, "create_order"):
            self._raw_create_order = self.exchange.create_order
            
            async def _master_breaker_create_order(symbol, order_type, side, amount, price=None, params=None):
                from core.config import TRADING_ENABLED, DRY_RUN
                if not TRADING_ENABLED or DRY_RUN:
                    self.log(f"🛡️ [MASTER_BREAKER_INTERCEPT] 阻斷底層交易所下單: {symbol} {side} {order_type} amount={amount} (TRADING_ENABLED={TRADING_ENABLED}, DRY_RUN={DRY_RUN})", "WARNING")
                    return {
                        "id": f"dry_run_{int(time.time() * 1000)}",
                        "status": "closed",
                        "filled": amount,
                        "amount": amount,
                        "price": price or 0.0,
                        "side": side,
                        "symbol": symbol,
                    }
                from core.services.entry_firewall import validate_account_entry
                from core.config import ENTRY_SUBMISSION_ENABLED
                params = dict(params or {})
                context = params.pop('_entry_context', None)
                is_live_mainnet = self._is_live_mainnet()

                # Hard safety: on Live Mainnet only an exchange-position-verified
                # reducing order may bypass the account circuit breaker gate.
                is_reducing = self._is_verified_reducing_order(symbol, side, amount, params)
                if is_live_mainnet and not is_reducing:
                    self._assert_live_entry_allowed()

                is_reduce = is_reducing or (not is_live_mainnet and (params.get('reduceOnly') in (True, 'true', 'TRUE') or params.get('closePosition') in (True, 'true', 'TRUE')))
                if not is_reduce:
                    if not ENTRY_SUBMISSION_ENABLED:
                        raise ValueError(
                            "[FORBIDDEN_ENTRY] BLOCKED_ENTRY_SUBMISSION_DISABLED"
                        )
                    if side not in ('buy', 'sell'):
                        raise ValueError('[FORBIDDEN_ENTRY] Invalid order side')
                    from core.services.entry_contract import KC_PENDING_CODES
                    signal_code = (
                        context.get("entry_signal_code")
                        if isinstance(context, dict) else None
                    )
                    if (
                        signal_code in KC_PENDING_CODES
                        and context.get("entry_authority") != "KC2BAR"
                    ):
                        raise ValueError(
                            "[FORBIDDEN_ENTRY] KC2BAR_AUTHORITY_CLAIM_REQUIRED"
                        )
                    from core.services.math_execution_gate import validate_entry_at_execution
                    math_allowed, math_reason = await validate_entry_at_execution(
                        self, symbol, 'LONG' if side == 'buy' else 'SHORT', context,
                    )
                    if not math_allowed:
                        message = f"[FORBIDDEN_ENTRY] {math_reason}"
                        self.log(f"ENTRY_MATH_GATE {symbol} {message}", "WARNING")
                        raise ValueError(message)
                    await validate_account_entry(
                        self, symbol, 'LONG' if side == 'buy' else 'SHORT', context)
                    from core.services.entry_contract import enforce_final_order_wick_gate
                    await enforce_final_order_wick_gate(
                        self, symbol, 'LONG' if side == 'buy' else 'SHORT',
                        entry_context=context,
                    )
                # Internal strategy metadata must never reach Binance parameters.
                self.log(f'[ORDER_SUBMIT] symbol={symbol} type={order_type} side={side} qty={amount}', 'INFO')
                try:
                    result = await self._raw_create_order(
                        to_binance_usdm_symbol(symbol),
                        order_type,
                        side,
                        amount,
                        price,
                        params,
                    )
                except Exception as exc:
                    self.log(f'[ORDER_REJECT] symbol={symbol} {type(exc).__name__}: {exc}', 'ERROR')
                    raise
                self.log(f'[ORDER_ACK] symbol={symbol} id={result.get("id")} status={result.get("status")}', 'INFO')
                return result

            self.exchange.create_order = _master_breaker_create_order
        # ==================================================
        self.balance = 0.0
        self.available_balance = 0.0
        self.realized_pnl = 0.0
        self.unrealized_pnl = 0.0
        self.positions: Dict[str, dict] = {}
        self.trades: List[dict] = []
        self.logs: List[dict] = []
        self.position_meta: Dict[str, dict] = {}
        self.channel_profit_reentries: Dict[str, dict] = {}
        self.closing_lock: set = set()
        self.on_trade_closed: Optional[Callable[[], None]] = None
        self.last_sync_at = 0.0
        self._markets_loaded = False
        self._orphan_protection_attempted: set = set()
        self.daily_date: Optional[str] = None
        self.daily_start_balance: float = 0.0
        self.daily_start_realized_pnl: float = 0.0
        self.daily_halt_logged: bool = False
        # 平倉時間唯一資料來源：不管平倉是主迴圈觸發還是 /api/prices、
        # /api/status 這些網頁輪詢呼叫觸發，都會記在這裡。原本冷卻時間是
        # engine.py 自己拿「這輪呼叫前後持倉少了誰」來判斷，但平倉如果是
        # 被網頁輪詢（跟主迴圈完全不同步、各自獨立呼叫 update_positions）
        # 觸發的，主迴圈的前後快照根本不會注意到，冷卻就完全不會生效。
        self.last_closed_at: Dict[str, float] = {}
        self.last_closed_side: Dict[str, str] = {}
        self.last_closed_price: Dict[str, float] = {}
        self.last_closed_trades: Dict[str, dict] = {}
        self._auto_close_reject_logged_at: Dict[tuple, float] = {}
        # 回踩漏斗事件與未成交原因；保存於既有 state，重啟後持續累積。
        self.pullback_outcome_stats: Dict[str, int] = {}
        # 初始開倉漏斗與各幣最新斷點；與交易狀態一起保存，重啟不歸零。
        self.entry_filter_stats: Dict[str, dict] = {
            "evaluations": 0, "outcomes": {}, "components": {}, "adjustments": {},
        }
        self.entry_filter_last: Dict[str, dict] = {}
        # 影子參數只比較候選資格，不下單；統計與每幣最新結果跨重啟保存。
        self.shadow_parameter_stats: Dict[str, dict] = {"evaluations": 0, "profiles": {}}
        self.shadow_parameter_last: Dict[str, dict] = {}
        # 真正掛在交易所的限價回調進場單追蹤，取代原本「軟體輪詢價格到了
        # 再送市價單」的 pending_pullbacks（見 engine.py）。keyed by symbol，
        # 一個 symbol 同時最多一張掛單。
        self.pending_limit_orders: Dict[str, dict] = {}
        # 同一 symbol 反覆掛單-撤單（見 place_limit_entry/cancel_pending_limit）
        # 時，只印第一次「掛單中」，之後同一個 symbol 連續沒成交就不再重複
        # 印掛單/撤銷——同一個 symbol 一直顯示卻沒有新結果，畫面上只是雜訊。
        # 真正成交時一定會印（見 _finalize_new_position 的開倉成功訊息），
        # 撤單/重掛的邏輯本身完全不受影響，只是省略中間重複的日誌行；
        # 想看目前是不是還在等，「📊 12幣訊號進度」摘要裡本來就有顯示。
        self._pending_retry_streak: Dict[str, int] = {}
        # ✅ 修正 Bug2：平倉失敗後的冷卻計時器，防止網路抖動期間連續暴力重試 API
        self._close_retry_after: Dict[str, float] = {}
        # 閃崩偵測：記錄上一次各 symbol 的 ticker 價格，用於計算單週期逆向幅度
        self._last_ticker_prices: Dict[str, float] = {}
        # 閃崩偵測：記錄各 symbol 上次觸發閃崩平倉的時間戳（冷卻計時）
        self._rapid_drop_cooldown: Dict[str, float] = {}
        self.breakout_qualification: Dict[str, dict] = {}
        self.pending_next_bar_wick: Dict[str, dict] = {}
        self.last_consumed_breakout_signal_id: Dict[str, str] = {}
        self.failed_breakout_revalidation: Dict[str, dict] = {}
        self.d0_in_flight_state: Dict[str, dict] = {}
        self.d0_consumed_state: Dict[str, str] = {}
        self.d0_failed_state: Dict[str, str] = {}
        self.d0_quarantine_state: Dict[str, bool] = {}
        self.tickers: Dict[str, float] = {}
        self.wait_entry_execution: Dict[str, dict] = {}
        self.staged_state_directory = f"{self._state_path()}.staged"
        # Account-level 15% circuit breaker (Live Mainnet only). Persisted;
        # never reset by refresh, restart, close or equity recovery.
        self.live_session_start_equity = None
        self.circuit_breaker_latched = False
        self.trigger_timestamp = None
        self.trigger_equity = None
        self.trigger_drawdown = None
        self.circuit_breaker_position_flattened = None
        self.circuit_breaker_status = None
        self.live_session_equity_available = False
        self._circuit_breaker_running = False
        self.staged_risk_runtimes = {}
        self._staged_stores = {}
        self._load_state()

    @staticmethod
    def credentials_configured() -> bool:
        return bool(BINANCE_API_KEY and BINANCE_SECRET)

    @staticmethod
    def _raw_symbol(symbol: str) -> str:
        return symbol.upper().replace("/", "").replace(":USDT", "")

    @staticmethod
    def _clean_symbol(symbol: str) -> str:
        raw = str(symbol).upper().replace("/", "").replace(":USDT", "")
        return f"{raw[:-4]}/USDT" if raw.endswith("USDT") else raw

    def _amount_to_precision(self, symbol: str, amount: float) -> str:
        return self.exchange.amount_to_precision(
            to_binance_usdm_symbol(symbol), amount,
        )

    def _price_to_precision(self, symbol: str, price: float) -> str:
        return self.exchange.price_to_precision(
            to_binance_usdm_symbol(symbol), price,
        )




    # ==================================================
    # [ACCOUNT CIRCUIT BREAKER] Live Mainnet 15% session drawdown latch
    # ==================================================
    CIRCUIT_BREAKER_EQUITY_RATIO = Decimal("0.85")

    @staticmethod
    def _is_live_mainnet() -> bool:
        from core.config import PAPER_TRADING, USE_DEMO_TRADING
        return (not PAPER_TRADING) and (not USE_DEMO_TRADING)

    @staticmethod
    def _parse_live_equity(value) -> Decimal:
        """Strict Decimal parse; malformed / non-finite / non-positive raises."""
        if value is None or isinstance(value, bool):
            raise ValueError("equity missing")
        parsed = Decimal(str(value).strip())
        if not parsed.is_finite() or parsed <= 0:
            raise ValueError(f"equity invalid: {value!r}")
        return parsed

    def _assert_live_entry_allowed(self) -> None:
        """Fail-closed opening-order gate for Live Mainnet."""
        if getattr(self, "circuit_breaker_latched", False):
            raise ValueError("[FORBIDDEN_ENTRY] Circuit Breaker Latched")
        try:
            self._parse_live_equity(getattr(self, "live_session_start_equity", None))
        except Exception:
            raise ValueError("[FORBIDDEN_ENTRY] Baseline Missing")
        if not getattr(self, "live_session_equity_available", False):
            raise ValueError("[FORBIDDEN_ENTRY] Equity Unavailable")

    def _is_verified_reducing_order(self, symbol, side, qty, params) -> bool:
        """True only if the order provably cannot increase exposure.

        reduceOnly/closePosition flag alone is NOT sufficient: the order side
        must oppose the exchange-synced position and qty must be > 0 and
        <= the current position qty. Anything unprovable fails closed."""
        try:
            params = params or {}
            flagged = (params.get("reduceOnly") in (True, 'true', 'TRUE')
                       or params.get("closePosition") in (True, 'true', 'TRUE'))
            if not flagged:
                return False
            pos = self.positions.get(self._clean_symbol(symbol))
            if not pos:
                return False
            pos_side = str(pos.get("side", "")).upper()
            order_side = str(side or "").lower()
            if not ((pos_side == "LONG" and order_side == "sell")
                    or (pos_side == "SHORT" and order_side == "buy")):
                return False
            pos_qty = abs(Decimal(str(pos.get("qty"))))
            if not pos_qty.is_finite() or pos_qty <= 0:
                return False
            if qty is None:
                # closePosition without quantity closes at most the position.
                return params.get("closePosition") in (True, 'true', 'TRUE')
            order_qty = Decimal(str(qty))
            return order_qty.is_finite() and Decimal("0") < order_qty <= pos_qty
        except Exception:
            return False

    async def _check_live_circuit_breaker(self) -> None:
        """Fetch exchange equity, evaluate the Decimal boundary, run flatten."""
        if not self._is_live_mainnet():
            return
        current_equity = None
        try:
            account_data = await self.exchange.fapiPrivateV2GetAccount()
            current_equity = self._parse_live_equity(
                (account_data or {}).get("totalMarginBalance"))
            self.live_session_equity_available = True
        except Exception as exc:
            self.live_session_equity_available = False
            self.log(f"⚠️ [CIRCUIT_BREAKER] equity unavailable, live entry blocked: {exc}", "WARNING")
        if current_equity is not None and not self.circuit_breaker_latched:
            try:
                baseline = self._parse_live_equity(self.live_session_start_equity)
            except Exception:
                baseline = None  # entry gate already blocks on missing baseline
            if baseline is not None and current_equity <= baseline * self.CIRCUIT_BREAKER_EQUITY_RATIO:
                self._latch_circuit_breaker(current_equity, baseline)
        if self.circuit_breaker_latched and self.circuit_breaker_position_flattened is not True:
            await self._run_circuit_breaker_flatten()

    def _latch_circuit_breaker(self, current_equity: Decimal, baseline: Decimal) -> None:
        """A. Persist LATCH first (before any exchange action)."""
        self.circuit_breaker_latched = True
        self.trigger_timestamp = time.time()
        self.trigger_equity = str(current_equity)
        self.trigger_drawdown = str((current_equity - baseline) / baseline)
        self.circuit_breaker_position_flattened = False
        self.circuit_breaker_status = "LATCHED"
        self.save_state(strict=True)
        self.log(
            f"🛑 [CIRCUIT_BREAKER] LATCHED equity={current_equity} baseline={baseline} "
            f"drawdown={self.trigger_drawdown}", "WARNING")

    async def _run_circuit_breaker_flatten(self) -> dict:
        """C..I. Exchange-authoritative flatten. Never cancels protective
        SL/TP and never uses local JSON as exchange truth."""
        report = {"positions_fetched": False, "entry_orders_cancelled": [],
                  "pending_entry_status": None, "close_attempts": [],
                  "position_flattened": False, "orphan_protection_candidates": []}
        if self._circuit_breaker_running:
            report["status"] = "ALREADY_RUNNING"
            return report
        self._circuit_breaker_running = True
        try:
            # C. Exchange-authoritative positions.
            try:
                raw_positions = await self.exchange.fapiPrivateV2GetPositionRisk()
                report["positions_fetched"] = True
            except Exception as exc:
                self.circuit_breaker_status = "BLOCKED_BY_RECONCILIATION:POSITIONS_UNAVAILABLE"
                self.log(f"🛑 [CIRCUIT_BREAKER] positionRisk unavailable: {exc}", "WARNING")
                report["status"] = self.circuit_breaker_status
                return report
            open_positions = [p for p in (raw_positions or [])
                              if abs(Decimal(str(p.get("positionAmt") or 0))) > 0]

            # D/E. Exchange-authoritative pending ENTRY orders, exact-ID cancel.
            try:
                open_orders = await self.exchange.fetch_open_orders()
            except Exception as exc:
                open_orders = None
                report["pending_entry_status"] = "BLOCKED_BY_RECONCILIATION"
                self.log(f"🛑 [CIRCUIT_BREAKER] open orders unavailable: {exc}", "WARNING")
            for order in open_orders or []:
                info = order.get("info") if isinstance(order.get("info"), dict) else {}
                protective = (order.get("reduceOnly") in (True, 'true', 'TRUE')
                              or info.get("reduceOnly") in (True, 'true', 'TRUE')
                              or info.get("closePosition") in (True, 'true', 'TRUE'))
                if protective or str(order.get("type", "")).lower() != "limit" or not order.get("id"):
                    continue  # F. Preserve protective / unknown orders.
                try:
                    await self.exchange.cancel_order(order["id"], order.get("symbol"))
                    report["entry_orders_cancelled"].append(order["id"])
                except Exception as exc:
                    self.log(f"🛑 [CIRCUIT_BREAKER] entry cancel failed id={order['id']}: {exc}", "WARNING")
            if open_orders is not None:
                report["pending_entry_status"] = "PROCESSED"

            # G. The account-level circuit breaker is independent of strategy
            # exits and must flatten every verified exchange position.
            for row in open_positions:
                signed = Decimal(str(row.get("positionAmt")))
                symbol = self._clean_symbol(row.get("symbol", ""))
                close_side = "sell" if signed > 0 else "buy"
                attempt = {"symbol": symbol, "qty": str(abs(signed)), "ok": False}
                try:
                    await self._raw_create_order(
                        to_binance_usdm_symbol(symbol),
                        "market",
                        close_side,
                        float(abs(signed)),
                        None,
                        {"reduceOnly": True},
                    )
                    attempt["ok"] = True
                except Exception as exc:
                    attempt["error"] = f"{type(exc).__name__}: {exc}"
                    self.log(f"🛑 [CIRCUIT_BREAKER] emergency close failed {symbol}: {exc}", "WARNING")
                report["close_attempts"].append(attempt)

            # H. Re-fetch PositionRisk; I. only flat symbols become orphan candidates.
            try:
                after = await self.exchange.fapiPrivateV2GetPositionRisk()
                remaining = [p for p in (after or [])
                             if abs(Decimal(str(p.get("positionAmt") or 0))) > 0]
                flattened = not remaining
            except Exception as exc:
                remaining, flattened = None, False
                self.log(f"🛑 [CIRCUIT_BREAKER] re-fetch positionRisk failed: {exc}", "WARNING")
            report["position_flattened"] = flattened
            if flattened:
                # Report only; Patch A forbids automatic orphan deletion.
                report["orphan_protection_candidates"] = [
                    self._clean_symbol(p.get("symbol", "")) for p in open_positions]
            self.circuit_breaker_position_flattened = flattened
            self.circuit_breaker_status = (
                "FLATTENED" if flattened else "POSITION_FLATTENED_FALSE")
            if report["pending_entry_status"] == "BLOCKED_BY_RECONCILIATION":
                self.circuit_breaker_status += "|PENDING_ENTRY_BLOCKED_BY_RECONCILIATION"
            self.save_state(strict=True)
            if not flattened:
                self.log("🛑 [CIRCUIT_BREAKER] POSITION_FLATTENED = FALSE; latch kept, entry blocked", "WARNING")
            report["status"] = self.circuit_breaker_status
            return report
        finally:
            self._circuit_breaker_running = False

    def _owner_reset_live_session_baseline(self, new_baseline, *, owner_authorized: bool = False) -> None:
        """Internal OWNER-only hook (no HTTP exposure). Sets a new baseline and
        clears the latch only with explicit authorization and a verified flat book."""
        if owner_authorized is not True:
            raise PermissionError("[CIRCUIT_BREAKER] owner authorization required")
        baseline = self._parse_live_equity(new_baseline)
        if self.circuit_breaker_latched and self.circuit_breaker_position_flattened is not True:
            raise PermissionError("[CIRCUIT_BREAKER] cannot reset before exchange-verified flat")
        self.live_session_start_equity = str(baseline)
        self.circuit_breaker_latched = False
        self.trigger_timestamp = self.trigger_equity = self.trigger_drawdown = None
        self.circuit_breaker_position_flattened = None
        self.circuit_breaker_status = "OWNER_RESET"
        self.save_state(strict=True)


    def _state_path(self) -> str:
        """Injected state path, else the production default STATE_FILE."""
        return getattr(self, "_state_file", None) or STATE_FILE

    def _load_state(self) -> None:
        state_file = self._state_path()
        if not os.path.exists(state_file):
            return
        try:
            with open(state_file, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self.realized_pnl = float(data.get("realized_pnl", 0.0))
            self.trades = data.get("trades", [])
            self.logs = data.get("logs", [])
            self.position_meta = data.get("position_meta", {})
            self.channel_profit_reentries = data.get("channel_profit_reentries", {})
            self.daily_date = data.get("daily_date")
            self.daily_start_balance = float(data.get("daily_start_balance", 0.0))
            self.daily_start_realized_pnl = float(data.get("daily_start_realized_pnl", 0.0))
            self.daily_halt_logged = bool(data.get("daily_halt_logged", False))
            self.last_closed_at = {
                str(k): float(v) for k, v in data.get("last_closed_at", {}).items()
            }
            self.last_closed_side = {
                str(k): str(v) for k, v in data.get("last_closed_side", {}).items()
            }
            details = data.get("last_closed_trade_details", {})
            if isinstance(details, dict):
                self.last_closed_trades = {
                    str(k): v for k, v in details.items() if isinstance(v, dict)
                }
            self.pullback_outcome_stats = {
                str(k): int(v) for k, v in data.get("pullback_outcome_stats", {}).items()
            }
            loaded_filter_stats = data.get("entry_filter_stats", {})
            if isinstance(loaded_filter_stats, dict):
                self.entry_filter_stats.update(loaded_filter_stats)
            loaded_filter_last = data.get("entry_filter_last", {})
            if isinstance(loaded_filter_last, dict):
                self.entry_filter_last = loaded_filter_last
            loaded_shadow_stats = data.get("shadow_parameter_stats", {})
            if isinstance(loaded_shadow_stats, dict):
                self.shadow_parameter_stats.update(loaded_shadow_stats)
            loaded_shadow_last = data.get("shadow_parameter_last", {})
            if isinstance(loaded_shadow_last, dict):
                self.shadow_parameter_last = loaded_shadow_last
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
            self.live_session_start_equity = data.get('live_session_start_equity')
            self.circuit_breaker_latched = bool(data.get('circuit_breaker_latched', False))
            self.trigger_timestamp = data.get('trigger_timestamp')
            self.trigger_equity = data.get('trigger_equity')
            self.trigger_drawdown = data.get('trigger_drawdown')
            self.circuit_breaker_position_flattened = data.get('circuit_breaker_position_flattened')
            self.circuit_breaker_status = data.get('circuit_breaker_status')
        except Exception:
            pass

    def save_state(self, *, strict: bool = False) -> None:
        state_file = self._state_path()
        os.makedirs(os.path.dirname(state_file), exist_ok=True)
        now_ts = time.time()
        last_closed_at = {
            symbol: ts for symbol, ts in self.last_closed_at.items()
            if now_ts - ts < 3600
        }
        last_closed_trade_details = {}
        for symbol, trade in getattr(self, "last_closed_trades", {}).items():
            if not isinstance(trade, dict):
                continue
            try:
                last_closed_trade_details[str(symbol)] = {
                    "side": str(trade["side"]).lower(),
                    "price": float(trade["price"]),
                    "bar_index": int(trade.get("bar_index", 0)),
                    "time": float(trade["time"]),
                    "timestamp_ms": int(
                        trade.get(
                            "timestamp_ms",
                            float(trade["time"]) * 1000,
                        )
                    ),
                    "reason": str(trade.get("reason", "")),
                }
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        payload = {
            "environment": "binance_usdm_legacy_testnet",
            "realized_pnl": self.realized_pnl,
            "trades": self.trades,
            "logs": self.logs[-200:],
            "position_meta": self.position_meta,
            "channel_profit_reentries": self.channel_profit_reentries,
            "daily_date": self.daily_date,
            "daily_start_balance": self.daily_start_balance,
            "daily_start_realized_pnl": self.daily_start_realized_pnl,
            "daily_halt_logged": self.daily_halt_logged,
            "last_closed_at": last_closed_at,
            "last_closed_side": {k: self.last_closed_side[k] for k in last_closed_at if k in self.last_closed_side},
            "last_closed_trade_details": last_closed_trade_details,
            "pullback_outcome_stats": self.pullback_outcome_stats,
            "entry_filter_stats": self.entry_filter_stats,
            "entry_filter_last": self.entry_filter_last,
            "breakout_qualification": self.breakout_qualification,
            "pending_next_bar_wick": self.pending_next_bar_wick,
            "last_consumed_breakout_signal_id": self.last_consumed_breakout_signal_id,
            "failed_breakout_revalidation": self.failed_breakout_revalidation,
            "d0_in_flight_state": self.d0_in_flight_state,
            "d0_consumed_state": self.d0_consumed_state,
            "d0_failed_state": self.d0_failed_state,
            "d0_quarantine_state": self.d0_quarantine_state,
            "shadow_parameter_stats": self.shadow_parameter_stats,
            "shadow_parameter_last": self.shadow_parameter_last,
            'live_session_start_equity': self.live_session_start_equity,
            'circuit_breaker_latched': self.circuit_breaker_latched,
            'trigger_timestamp': self.trigger_timestamp,
            'trigger_equity': self.trigger_equity,
            'trigger_drawdown': self.trigger_drawdown,
            'circuit_breaker_position_flattened': self.circuit_breaker_position_flattened,
            'circuit_breaker_status': self.circuit_breaker_status,
        }
        tmp_file = f"{state_file}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                if strict:
                    handle.flush()
                    os.fsync(handle.fileno())
            os.replace(tmp_file, state_file)
            if strict:
                directory = os.open(os.path.dirname(state_file), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except Exception:
            if strict:
                raise

    def log(self, message: str, level: str = "INFO") -> None:
        # 視覺層過濾：將 'Mandatory_Fail: KEY(...)' 顯示成括號內的中文說明，或移除前綴並替換下劃線
        if isinstance(message, str) and "Mandatory_Fail:" in message:
            m = re.search(r"Mandatory_Fail:\s*[A-Za-z0-9_]+\(([^)]*)\)", message)
            if m:
                message = message.replace(m.group(0), m.group(1))
            else:
                message = re.sub(r"Mandatory_Fail:\s*", "", message).replace("_", " ")

        self.logs.append({
            "time": get_taipei_time_short(),
            "timestamp": time.time(),
            "text": message,
            "level": level,
        })
        self.save_state()
        if level == "DANGER":
            notify_email(f"[Binance Bot] {message}")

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
        """台北時區跨日就重置今日虧損熔斷的計算基準。"""
        today = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")
        if self.daily_date != today:
            self.daily_date = today
            self.daily_start_balance = self.balance
            self.daily_start_realized_pnl = self.realized_pnl
            self.daily_halt_logged = False

    def daily_loss_limit_hit(self) -> tuple:
        """回傳 (是否觸發熔斷, 今日虧損百分比)。觸發時只暫停開新倉，
        既有持倉的止損/止利不受影響，隔天（台北時區）自動重置。"""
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
        return max(0.0, self.available_balance)

    def get_wallet_balance(self) -> float:
        return self.balance

    async def initialize(self) -> None:
        if not self.credentials_configured():
            raise RuntimeError("8006 Demo Trading API Key 尚未設定")
        await self.exchange.load_markets()
        self._markets_loaded = True
        from core.services.exits.staged_testnet_runtime import restore_testnet_staged
        await restore_testnet_staged(self)
        await self._cancel_orphan_entry_orders()
        native_exit_cleanup_before_refresh = (
            await self._cancel_trend_lock_native_profit_exits()
        )
        await self.refresh(force=True)
        native_exit_cleanup_after_refresh = (
            await self._cancel_trend_lock_native_profit_exits()
        )
        self._trend_lock_native_exit_cleanup_complete = bool(
            native_exit_cleanup_before_refresh and native_exit_cleanup_after_refresh
        )
        stops_restored = await self._restore_exchange_initial_stops()
        self._trend_lock_native_exit_cleanup_complete = bool(
            self._trend_lock_native_exit_cleanup_complete and stops_restored
        )

    async def enable_staged_risk(self, symbol, risk_params, entry_order_ids):
        from core.services.exits.staged_testnet_runtime import enable_testnet_staged
        return await enable_testnet_staged(self, symbol, risk_params, entry_order_ids)

    async def _cancel_orphan_entry_orders(self) -> None:
        """開機時清掉「軟體重啟後失去追蹤，但交易所還留著」的孤兒進場限價單。
        place_limit_entry() 掛的是一般 LIMIT 單；SL/TP 保護單是另一種
        algoOrder（CONDITIONAL）類型，不會被這裡誤刪。如果機器人剛好在
        限價單還沒成交時重啟，pending_limit_orders 這個記憶體追蹤會被
        清空，但單子還留在交易所——放著不管，之後萬一意外成交，就會變成
        一個沒有止損止盈保護的裸倉。開機時主動清掉這種殘留單，之後由
        正常的訊號掃描重新評估要不要掛新單。

        Binance USDM 合約的 fetchOpenOrders() 不指定 symbol 時會被限流拒絕
        （"fetching open orders without specifying a symbol is rate-limited"），
        所以逐幣種查詢目前牌面（DEFAULT_SYMBOLS）——涵蓋絕大多數會發生的
        情況，牌面之外的舊幣種孤兒單機率很低，先不處理。"""
        for symbol in DEFAULT_SYMBOLS:
            if symbol in self.staged_risk_runtimes:
                continue
            try:
                open_orders = await self.exchange.fetch_open_orders(symbol)
            except Exception as exc:
                self.log(f"⚠️ 檢查 {symbol} 孤兒掛單失敗（略過）：{type(exc).__name__}: {exc}", "WARNING")
                continue
            for order in open_orders:
                if order.get("type") != "limit":
                    continue
                try:
                    await self.exchange.cancel_order(order["id"], symbol)
                    self.log(
                        f"🧹 [孤兒掛單清理] 取消重啟前殘留的限價單 {symbol} "
                        f"{order.get('side')} @ {order.get('price')}",
                        "WARNING",
                    )
                except Exception as exc:
                    self.log(f"⚠️ 清理孤兒掛單失敗 {symbol}：{type(exc).__name__}: {exc}", "WARNING")
            await asyncio.sleep(0.05)

    async def _recover_order_after_timeout(
        self, symbol: str, order_side: str, price_str: str
    ) -> Optional[dict]:
        """create_order 逾時（執行狀態未知）後，查詢交易所目前掛單，確認
        這筆訂單究竟有沒有真的送出去。重試幾次是因為交易所端處理延遲的單
        可能要一兩秒才會出現在 fetch_open_orders() 裡，不是查一次沒有就
        代表真的沒掛上。"""
        for _ in range(3):
            await asyncio.sleep(1.0)
            try:
                open_orders = await self.exchange.fetch_open_orders(symbol)
            except Exception:
                continue
            for order in open_orders:
                if (
                    order.get("type") == "limit"
                    and str(order.get("side", "")).lower() == order_side
                    and abs(float(order.get("price") or 0.0) - float(price_str)) < 1e-9
                ):
                    return order
        return None

    async def _sync_exchange_balance(self) -> None:
        """Refresh cached USDT wallet/available balance from Binance Futures."""
        if not self.exchange:
            raise RuntimeError("exchange unavailable")
        if hasattr(self.exchange, "fetch_balance"):
            balance = await self.exchange.fetch_balance()
            usdt = balance.get("USDT", {}) if isinstance(balance, dict) else {}
            free = usdt.get("free") if isinstance(usdt, dict) else None
            total = usdt.get("total") if isinstance(usdt, dict) else None
            info = balance.get("info", {}) if isinstance(balance, dict) else {}
            assets = info.get("assets", []) if isinstance(info, dict) else []
            raw_usdt = next(
                (row for row in assets if row.get("asset") == "USDT"), {}
            ) if isinstance(assets, list) else {}
            wallet = total if total is not None else raw_usdt.get("walletBalance")
            available = free if free is not None else raw_usdt.get("availableBalance")
            if wallet is not None and available is not None:
                wallet_value, available_value = float(wallet), float(available)
                if not all(math.isfinite(v) and v >= 0 for v in (wallet_value, available_value)):
                    raise ValueError("invalid USDT balance from exchange")
                self.balance = wallet_value
                self.available_balance = available_value
                return
        # Compatibility fallback for the project's Binance USDⓈ-M adapter.
        balance_rows = await self.exchange.fapiPrivateV2GetBalance()
        usdt = next((row for row in balance_rows if row.get("asset") == "USDT"), {})
        self.balance = float(usdt.get("balance") or 0.0)
        self.available_balance = float(usdt.get("availableBalance") or self.balance)
        if not all(math.isfinite(v) and v >= 0 for v in (self.balance, self.available_balance)):
            raise ValueError("invalid USDT balance from exchange")

    async def refresh(self, force: bool = False) -> float:
        now = time.time()
        if not force and now - self.last_sync_at < 5.0:
            return self.unrealized_pnl

        from core.services.exits.staged_risk_service import refresh_staged_runtimes
        await refresh_staged_runtimes(self)

        previous = dict(self.positions)
        close_generation = dict(getattr(self, "_close_generation", {}))
        # Account circuit breaker runs first (Live Mainnet only; no-op otherwise).
        try:
            await self._check_live_circuit_breaker()
        except Exception as exc:
            self.live_session_equity_available = False
            self.log(f"⚠️ [CIRCUIT_BREAKER] check error, live entry blocked: {exc}", "WARNING")

        await self._sync_exchange_balance()
        self._check_daily_reset()

        raw_positions = await self.exchange.fapiPrivateV2GetPositionRisk()
        active = {}
        for row in raw_positions:
            signed_qty = float(row.get("positionAmt") or 0.0)
            if abs(signed_qty) <= 0:
                continue
            symbol = self._clean_symbol(row.get("symbol", ""))
            if close_generation.get(symbol, 0) != getattr(self, "_close_generation", {}).get(symbol, 0):
                continue  # Discard a response that started before this close completed.
            if symbol in self.closing_lock:
                if symbol in self.positions:
                    active[symbol] = self.positions[symbol]
                continue  # Do not resurrect a just-closed position from a stale response.
            side = "LONG" if signed_qty > 0 else "SHORT"
            qty = abs(signed_qty)
            entry_price = float(row.get("entryPrice") or 0.0)
            old_position = previous.get(symbol)
            same_position = bool(
                old_position
                and str(old_position.get("side") or "").upper() == side
                and math.isclose(
                    float(old_position.get("entry_price") or 0.0),
                    entry_price,
                    rel_tol=1e-10,
                    abs_tol=0.0,
                )
            )
            meta = self.position_meta.setdefault(symbol, {})
            if not same_position:
                entry_bar = initialize_synced_position_state(
                    meta,
                    side=side,
                    entry_price=entry_price,
                    observed_at_ms=int(now * 1000),
                    state_keys=DUAL_TRACK_STATE_KEYS,
                )
                self.log(
                    f"POSITION_SYNC_NEW symbol={symbol} side={side} "
                    f"entry_price={entry_price:.8g} entry_bar_ms={entry_bar} "
                    "exit_state=RESET",
                    "INFO",
                )
            else:
                entry_bar = current_candle_open_ms(
                    meta.get("entry_kline_open_time")
                    or old_position.get("entry_kline_open_time")
                    or meta.get("open_timestamp")
                    or old_position.get("open_timestamp")
                    or now * 1000
                )
                if entry_bar is None:
                    entry_bar = current_candle_open_ms(now * 1000)
                meta.setdefault("open_timestamp", float(old_position.get("open_timestamp") or now))
                meta.setdefault("entry_kline_open_time", entry_bar)
            raw_mark_price = row.get("markPrice")
            try:
                mark_price = float(raw_mark_price)
            except (TypeError, ValueError, OverflowError):
                mark_price = 0.0
            ticker_keys = (
                symbol,
                f"{symbol}:USDT",
                to_binance_usdm_symbol(symbol),
                to_binance_usdm_symbol(symbol).removesuffix(":USDT"),
            )
            ticker_price = next(
                (
                    self.tickers[key]
                    for key in ticker_keys
                    if self.tickers.get(key) is not None
                ),
                None,
            )
            if ticker_price is not None:
                try:
                    ticker_price = float(ticker_price)
                except (TypeError, ValueError, OverflowError):
                    ticker_price = None
                if (
                    ticker_price is not None
                    and (not math.isfinite(ticker_price) or ticker_price <= 0)
                ):
                    ticker_price = None
            mark_price_is_missing = (
                not math.isfinite(mark_price) or mark_price <= 0
            )
            mark_price_is_entry_fallback = (
                mark_price > 0
                and entry_price > 0
                and math.isclose(mark_price, entry_price, rel_tol=1e-12, abs_tol=0.0)
                and ticker_price is not None
                and not math.isclose(
                    ticker_price, mark_price, rel_tol=1e-12, abs_tol=0.0,
                )
            )
            if ticker_price is not None and (
                mark_price_is_missing or mark_price_is_entry_fallback
            ):
                mark_price = ticker_price
            elif mark_price_is_missing:
                mark_price = entry_price
            leverage = int(float(row.get("leverage") or get_leverage(symbol)))
            # 獲利了結參考提醒（純顯示，不影響三階段自動移動停利）：目前
            # 無槓桿浮盈跟至今最高浮盈（跟 update_positions() 的
            # highest_pnl_pct 共用同一個 meta 欄位）比較，回吐超過
            # PROFIT_ALERT_GIVEBACK_RATIO 就標記提醒，讓使用者比自動
            # Tier3 機制更早看到「已經從高點回落不少」。
            pnl_pct = (
                (mark_price - entry_price) / entry_price if side == "LONG"
                else (entry_price - mark_price) / entry_price
            ) if entry_price > 0 else 0.0
            peak_pnl_pct = max(meta.get("highest_pnl_pct", pnl_pct), pnl_pct)
            profit_giveback_ratio = (
                (peak_pnl_pct - pnl_pct) / peak_pnl_pct if peak_pnl_pct > 0 else 0.0
            )
            profit_alert = pnl_pct > 0 and profit_giveback_ratio >= PROFIT_ALERT_GIVEBACK_RATIO
            active[symbol] = {
                "symbol": symbol,
                "side": side,
                "entry_price": entry_price,
                "qty": qty,
                "margin": abs(entry_price * qty) / max(leverage, 1),
                "leverage": leverage,
                "sl": float(meta.get("sl") or 0.0),
                "tp": float(meta.get("tp") or 0.0),
                "atr": float(meta.get("atr") or entry_price * 0.015),
                "open_timestamp": float(meta.get("open_timestamp") or (float(row.get("updateTime", now * 1000)) / 1000.0)),
                "entry_kline_open_time": meta.get("entry_kline_open_time", entry_bar),
                "open_time": meta.get("open_time") or get_taipei_now_str(),
                "reason": meta.get("reason") or "Binance Demo Trading existing position",
                "signal_score": meta.get("signal_score"),
                **{key: meta.get(key) for key in ENTRY_CONTEXT_KEYS},
                **{key: copy.deepcopy(meta[key]) for key in DUAL_TRACK_STATE_KEYS
                   if meta.get(key) is not None},
                **{
                    key: meta[key]
                    for key in (
                        "highest_price",
                        "lowest_price",
                        "profit_floor_armed",
                        "staged_profit_lock_state",
                    )
                    if meta.get(key) is not None
                },
                "mark_price": mark_price,
                "liquidation_price": float(row.get("liquidationPrice") or 0.0),
                "unrealized_pnl": (
                    (mark_price - entry_price) * qty
                    * (1 if side == "LONG" else -1)
                    if ticker_price is not None and (
                        mark_price_is_missing or mark_price_is_entry_fallback
                    )
                    else float(row.get("unRealizedProfit") or 0.0)
                ),
                "peak_pnl_pct": peak_pnl_pct,
                "profit_alert": profit_alert,
            }

        self.positions = active
        self.unrealized_pnl = sum(
            float(position.get("unrealized_pnl") or 0.0)
            for position in active.values()
        )
        self.last_sync_at = now

        for symbol, old_position in previous.items():
            if (symbol in active or symbol in self.closing_lock
                    or close_generation.get(symbol, 0) != getattr(self, "_close_generation", {}).get(symbol, 0)):
                continue
            if symbol in self._staged_stores:
                from core.services.exits.staged_testnet_runtime import record_staged_close
                record_staged_close(self, symbol)
                continue
            if staged_enabled(old_position, self.position_meta.get(symbol, {})):
                continue
            await self._record_external_close(symbol, old_position)

        for symbol in tuple(self._staged_stores):
            if symbol not in active:
                from core.services.exits.staged_testnet_runtime import record_staged_close
                record_staged_close(self, symbol)

        active_symbols = set(active)
        for symbol in list(self.position_meta):
            if (symbol not in active_symbols and symbol not in self.closing_lock
                    and not staged_enabled({}, self.position_meta[symbol])):
                self.position_meta.pop(symbol, None)
        self.save_state()
        asyncio.create_task(self._fetch_exchange_order_snapshot())
        return self.unrealized_pnl

    async def reconcile_wait_entry_claims(self, authority, symbol: str) -> None:
        claims = authority.unknown_claims(symbol)
        if not claims:
            return
        await self.refresh(force=True)
        terminal_statuses = {"closed", "canceled", "expired", "rejected"}
        for claim in claims:
            client_order_id = claim.get("client_order_id")
            if not isinstance(client_order_id, str) or not client_order_id:
                continue
            try:
                order = await self.exchange.fetch_order(
                    None,
                    symbol,
                    {"origClientOrderId": client_order_id},
                )
            except ccxt.OrderNotFound:
                continue
            except ccxt.NetworkError as exc:
                self.log(
                    f"WAIT_RECONCILIATION_DEFERRED {symbol}: "
                    f"{type(exc).__name__}: {exc}",
                    "WARNING",
                )
                continue
            status = str(order.get("status") or "").lower()
            if status not in terminal_statuses:
                continue
            try:
                filled_qty = float(order.get("filled") or 0.0)
            except (TypeError, ValueError, OverflowError):
                continue
            await self.refresh(force=True)
            position = self.positions.get(symbol)
            position_claim_id = (
                position.get("entry_authority_claim_id")
                or position.get("wait_trigger_id")
                if position
                else None
            )
            position_uuid = position.get("position_uuid") if position else None
            authority.reconcile(
                claim["trigger_id"],
                filled_qty=filled_qty,
                position_present=bool(
                    position
                    and position_claim_id == claim["trigger_id"]
                    and position_uuid == claim.get("position_uuid")
                ),
                order_reconciled=True,
            )

    async def _fetch_exchange_order_snapshot(self) -> None:
        """PATCH A: Read-only reconciliation of exchange state vs local state.
        Never modifies local state, only compares and logs differences (SHADOW MODE)."""
        try:
            snapshot = {
                "exchange_positions": {},
                "exchange_pending_entries": {},
                "exchange_normal_reduce_only_orders": {},
                "exchange_algo_stop_orders": {},
                "exchange_algo_take_profit_orders": {}
            }
            
            symbols_to_check = set(self.positions.keys()) | set(self.pending_limit_orders.keys()) | set(self.position_meta.keys())
            
            for symbol in symbols_to_check:
                try:
                    normal_orders = await self.exchange.fetch_open_orders(symbol)
                    algo_orders = await self.exchange.request("openAlgoOrders", "fapiPrivate", "GET", {"symbol": self._raw_symbol(symbol)})
                except Exception as exc:
                    self.log(f"⚠️ [Shadow Recon] API Error for {symbol}: {type(exc).__name__}: {exc}", "WARNING")
                    self._reconciliation_status = "ERROR"
                    return
                
                for order in normal_orders:
                    order_id = order.get("id")
                    info = order.get("info", {})
                    is_reduce = info.get("reduceOnly") in (True, 'true', 'TRUE')
                    if order.get("type") == "limit" and not is_reduce:
                        snapshot["exchange_pending_entries"][order_id] = order
                    elif is_reduce:
                        snapshot["exchange_normal_reduce_only_orders"][order_id] = order
                    else:
                        self.log(f"⚠️ [Shadow Recon] UNKNOWN_ORDER_CLASSIFICATION: {symbol} ID={order_id} type={order.get('type')}", "WARNING")
                
                for algo in algo_orders:
                    algo_id = algo.get("algoId") or algo.get("id")
                    a_type = algo.get("type")
                    if a_type == "STOP_MARKET":
                        snapshot["exchange_algo_stop_orders"].setdefault(symbol, []).append(algo)
                    elif a_type == "TAKE_PROFIT_MARKET":
                        snapshot["exchange_algo_take_profit_orders"].setdefault(symbol, []).append(algo)
                    else:
                        self.log(f"⚠️ [Shadow Recon] UNKNOWN ALGO TYPE: {symbol} ID={algo_id} type={a_type}", "WARNING")

            self._reconciliation_status = "SUCCESS"
            
            for symbol, pos in self.positions.items():
                local_sl = float(self.position_meta.get(symbol, {}).get("sl", 0.0))
                local_tp = float(self.position_meta.get(symbol, {}).get("tp", 0.0))
                
                # Check SLs
                algo_sls = snapshot["exchange_algo_stop_orders"].get(symbol, [])
                working_sls = [s for s in algo_sls if s.get("algoStatus") == "WORKING"]
                if len(working_sls) == 1:
                    exch_sl_price = float(working_sls[0].get("stopPrice") or working_sls[0].get("triggerPrice", 0.0))
                    if abs(exch_sl_price - local_sl) > 1e-6:
                        self.log(f"⚠️ [Shadow Recon] SL_PRICE_MISMATCH for {symbol}: Local={local_sl} Exchange={exch_sl_price}", "WARNING")
                elif len(working_sls) > 1:
                    self.log(f"⚠️ [Shadow Recon] MULTIPLE_EXCHANGE_SL for {symbol}: {len(working_sls)} active SLs", "WARNING")
                elif len(working_sls) == 0:
                    if local_sl > 0:
                        self.log(f"⚠️ [Shadow Recon] SL_LOCAL_ONLY for {symbol}: Local={local_sl} Exchange=MISSING", "WARNING")
                    else:
                        self.log(f"⚠️ [Shadow Recon] POSITION_EXCHANGE_ONLY with NO SL for {symbol}", "WARNING")

                # Check TPs
                algo_tps = snapshot["exchange_algo_take_profit_orders"].get(symbol, [])
                working_tps = [s for s in algo_tps if s.get("algoStatus") == "WORKING"]
                if len(working_tps) == 0 and local_tp > 0:
                    self.log(f"⚠️ [Shadow Recon] TP_LOCAL_ONLY for {symbol}: Local={local_tp} Exchange=MISSING", "WARNING")
                elif len(working_tps) > 0 and local_tp <= 0:
                    self.log(f"⚠️ [Shadow Recon] TP_EXCHANGE_ONLY for {symbol}: {len(working_tps)} active TPs", "WARNING")

            for symbol, sls in snapshot["exchange_algo_stop_orders"].items():
                working_sls = [s for s in sls if s.get("algoStatus") == "WORKING"]
                if working_sls and symbol not in self.positions:
                    self.log(f"⚠️ [Shadow Recon] ORPHAN_REDUCE_ONLY_ORDER (SL) for {symbol} but no active position", "WARNING")

            exch_pending = [o for o in snapshot["exchange_pending_entries"].values()]
            exch_pending_symbols = {o.get("symbol") for o in exch_pending}
            for symbol in exch_pending_symbols:
                if symbol not in self.pending_limit_orders:
                    self.log(f"⚠️ [Shadow Recon] PENDING_ENTRY_EXCHANGE_ONLY for {symbol}", "WARNING")
            for symbol in self.pending_limit_orders:
                if not any(o.get("symbol") == self._raw_symbol(symbol) for o in exch_pending):
                    self.log(f"⚠️ [Shadow Recon] PENDING_ENTRY_LOCAL_ONLY for {symbol}", "WARNING")

        except Exception as exc:
            self.log(f"⚠️ [Shadow Recon] Critical Error: {exc}", "WARNING")
            self._reconciliation_status = "ERROR"

    @staticmethod
    def _protection_type_from_order(order: dict) -> Optional[str]:
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        values = [
            order.get("type"), order.get("orderType"), order.get("origType"),
            info.get("type"), info.get("orderType"), info.get("origType"),
        ]
        normalized = " ".join(str(value).upper() for value in values if value)
        if "TAKE_PROFIT" in normalized:
            return "TP"
        if "STOP" in normalized:
            return "SL"
        return None

    @staticmethod
    def _is_native_profit_exit_order(order: dict) -> bool:
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        normalized = " ".join(str(value).upper() for value in (
            order.get("type"), order.get("orderType"), order.get("origType"),
            info.get("type"), info.get("orderType"), info.get("origType"),
        ) if value)
        return "TAKE_PROFIT" in normalized or "TRAILING_STOP" in normalized

    async def _classify_external_close(
        self, symbol: str, position: dict, closing_fills: List[dict], close_price: float
    ) -> tuple[str, str]:
        """優先讀實際成交訂單類型；API 未提供時才用 SL/TP 觸發價兜底。"""
        for fill in closing_fills:
            exit_type = self._protection_type_from_order(fill)
            if exit_type:
                break
            info = fill.get("info") if isinstance(fill.get("info"), dict) else {}
            order_id = fill.get("order") or fill.get("orderId") or info.get("orderId")
            if not order_id or not hasattr(self.exchange, "fetch_order"):
                continue
            try:
                order = await self.exchange.fetch_order(str(order_id), symbol)
                exit_type = self._protection_type_from_order(order)
                if exit_type:
                    break
            except Exception:
                continue
        else:
            exit_type = None

        if not exit_type:
            sl = float(position.get("sl") or 0.0)
            tp = float(position.get("tp") or 0.0)
            tolerance = abs(close_price) * 0.002
            if position.get("side") == "LONG":
                if tp > 0 and close_price >= tp - tolerance:
                    exit_type = "TP"
                elif sl > 0 and close_price <= sl + tolerance:
                    exit_type = "SL"
            else:
                if tp > 0 and close_price <= tp + tolerance:
                    exit_type = "TP"
                elif sl > 0 and close_price >= sl - tolerance:
                    exit_type = "SL"

        # 移動保本／移動停利仍是透過 STOP 類訂單成交，但它不是原始虧損
        # 止損。只要保護線已移到進場價有利側，或實際成交價仍在有利側，
        # 就獨立標記為獲利保護，避免停損率把正收益出場算成策略失敗。
        if exit_type == "SL":
            side = str(position.get("side") or "").upper()
            entry_price = float(position.get("entry_price") or 0.0)
            sl = float(position.get("sl") or 0.0)
            favorable_stop = (
                (side == "LONG" and sl > entry_price)
                or (side == "SHORT" and 0 < sl < entry_price)
            ) if entry_price > 0 else False
            favorable_fill = (
                (side == "LONG" and close_price > entry_price)
                or (side == "SHORT" and 0 < close_price < entry_price)
            ) if entry_price > 0 else False
            if favorable_stop or favorable_fill:
                exit_type = "PROFIT_PROTECT"

        reasons = {
            "TP": "Binance Demo Trading 止盈單成交 (Take-Profit)",
            "SL": "Binance Demo Trading 止損單成交 (Stop-Loss)",
            "PROFIT_PROTECT": "Binance Demo Trading 獲利保護單成交 (Profit-Protect)",
        }
        return exit_type or "OTHER", reasons.get(exit_type, "Binance Demo Trading 外部平倉（類型未識別）")

    async def _record_external_close(self, symbol: str, position: dict) -> None:
        if symbol in self.closing_lock:
            return
        self.closing_lock.add(symbol)
        self.last_closed_at[symbol] = time.time()
        self.last_closed_side[symbol] = position.get("side", "")
        try:
            await self._cancel_all_orders(symbol)
            self.positions.pop(symbol, None)
            # position["mark_price"]/["unrealized_pnl"] 是上一次 refresh()（最多5秒前）
            # 快取的近似值，不是真正觸發保護單當下的成交價，會跟實際損益有落差。
            # 改成向交易所查詢最近的實際成交紀錄，取真正的平倉均價來算損益。
            close_price = float(position.get("mark_price") or position["entry_price"])
            closing_fills: List[dict] = []
            try:
                close_side = "sell" if position["side"] == "LONG" else "buy"
                recent_trades = await self.exchange.fetch_my_trades(symbol, limit=5)
                cutoff_ms = (time.time() - 300) * 1000
                closing_fills = [
                    t for t in recent_trades
                    if t.get("side") == close_side and (t.get("timestamp") or 0) >= cutoff_ms
                ]
                fill_qty = sum(float(t["amount"]) for t in closing_fills)
                if fill_qty > 0:
                    close_price = sum(float(t["price"]) * float(t["amount"]) for t in closing_fills) / fill_qty
            except Exception:
                pass  # 查詢失敗就退回用快取的 mark_price 估算
            exit_type, exit_reason = await self._classify_external_close(
                symbol, position, closing_fills, close_price
            )
            # 損益改用 Binance 官方的已實現損益帳本（REALIZED_PNL income）為準，
            # 不再自己拿成交明細反推——反推容易把移動止利換單過程中的零碎成交
            # 也算進去，導致跟實際損益對不上。close_price 只用來顯示、算手續費。
            raw_pnl = None
            try:
                income_rows = await self.exchange.fapiPrivateGetIncome({
                    "symbol": self._raw_symbol(symbol),
                    "incomeType": "REALIZED_PNL",
                    "limit": 20,
                })
                cutoff_ms = (time.time() - 300) * 1000
                recent_pnl_rows = [
                    r for r in income_rows if float(r.get("time", 0)) >= cutoff_ms
                ]
                if recent_pnl_rows:
                    raw_pnl = sum(float(r.get("income", 0)) for r in recent_pnl_rows)
            except Exception:
                pass
            if raw_pnl is None:
                if position["side"] == "LONG":
                    raw_pnl = (close_price - position["entry_price"]) * position["qty"]
                else:
                    raw_pnl = (position["entry_price"] - close_price) * position["qty"]
            open_fee = position["entry_price"] * position["qty"] * TAKER_FEE_RATE
            close_fee = close_price * position["qty"] * TAKER_FEE_RATE
            total_fee = open_fee + close_fee
            net_pnl = raw_pnl - total_fee
            self.realized_pnl += net_pnl
            close_timestamp_ms = int(time.time() * 1000)
            self.trades.insert(0, {
                "id": close_timestamp_ms,
                "time": get_taipei_now_str("%m/%d %H:%M:%S"),
                "symbol": symbol,
                "action": f"CLOSE_{position['side']}",
                "side": position["side"],
                "price": close_price,
                "qty": position["qty"],
                "amount": position.get("margin", 0.0),
                "fee": round(total_fee, 4),
                "pnl": round(net_pnl, 4),
                "status": "CLOSED",
                "reason": exit_reason,
                "exit_type": exit_type,
                **{key: position.get(key) for key in ENTRY_CONTEXT_KEYS},
            })
            if not hasattr(self, "last_closed_trades"):
                self.last_closed_trades = {}
            self.last_closed_trades[symbol] = {
                "side": str(position["side"]).lower(),
                "price": float(close_price),
                "bar_index": int(close_timestamp_ms // 60_000),
                "time": time.time(),
                "timestamp_ms": close_timestamp_ms,
                "reason": str(exit_reason),
            }
            from core.services.post_exit_reentry_guard import (
                record_post_exit_1m_lock,
            )
            record_post_exit_1m_lock(
                self, symbol, position["side"], exit_reason, close_timestamp_ms,
            )
            self.position_meta.pop(symbol, None)
            self.save_state()
            self.log(
                f"🏁 Binance Demo Trading 已平倉 [{position['side']}] {symbol} | {exit_reason} | "
                f"損益: {net_pnl:+.2f} USDT (手續費: {total_fee:.4f})",
                "SUCCESS" if net_pnl >= 0 else "DANGER",
            )
            if self.on_trade_closed:
                try:
                    self.on_trade_closed()
                except Exception:
                    pass
        finally:
            self.closing_lock.discard(symbol)
    async def update_positions(self, ticker_prices: Dict[str, float]) -> float:
        self.tickers = ticker_prices
        await self.refresh()

        from core.config import is_live_trading_allowed
        allow_live_exits = is_live_trading_allowed()

        # Pure state calculation mode: never execute embedded closes during ticker polling
        if not allow_live_exits:
            total_unrealized = 0.0
            for symbol, pos in list(self.positions.items()):
                curr_p = ticker_prices.get(symbol) or ticker_prices.get(f"{symbol}:USDT") or ticker_prices.get(symbol.replace('/USDT', ''))
                if curr_p is None:
                    continue
                curr_p = float(curr_p)
                side = pos.get("side", "")
                entry_p = float(pos.get("entry_price", 0.0))
                qty = float(pos.get("amount") or pos.get("qty") or 0.0)
                if entry_p > 0 and qty > 0:
                    pnl = (curr_p - entry_p) * qty if side == "LONG" else (entry_p - curr_p) * qty
                    pos["unrealized_pnl"] = round(pnl, 4)
                    pos["current_price"] = curr_p
                    total_unrealized += pnl
            self.unrealized_pnl = total_unrealized
            self.save_state()
            return self.unrealized_pnl

        for symbol, pos in list(self.positions.items()):
            from core.services.lobster_5m_policy import lobster_5m_policy_enabled
            if lobster_5m_policy_enabled(symbol):
                meta = self.position_meta.setdefault(symbol, {})
                for source in (pos, meta):
                    source.update(
                        sl=0.0, stop_loss=0.0, stop_loss_price=0.0,
                        atr_sl=0.0, initial_sl=0.0, initial_risk=0.0,
                        tp=0.0, take_profit_price=0.0,
                        trailing_stop_price=0.0,
                    )
                continue
            if staged_enabled(pos, self.position_meta.get(symbol, {})):
                # The staged dispatcher/transport owns all exits and protection.
                continue
            entry_mode = str(
                pos.get('entry_mode') or self.position_meta.get(symbol, {}).get('entry_mode') or ''
            ).upper()
            from core.symbol_aliases import is_auto_entry_symbol
            if (
                entry_mode in ('WILD_SWING', 'CHANNEL_SWING')
                or is_auto_entry_symbol(symbol)
            ):
                curr_p = (
                    ticker_prices.get(symbol)
                    or ticker_prices.get(f"{symbol}:USDT")
                    or ticker_prices.get(symbol.replace('/USDT', ''))
                )
                if curr_p is not None:
                    stopped = await enforce_hard_stop(self, symbol, float(curr_p))
                    if not stopped:
                        await enforce_atr_protection(self, symbol, float(curr_p))
                continue
            curr_p = ticker_prices.get(symbol) or ticker_prices.get(f"{symbol}:USDT") or ticker_prices.get(symbol.replace('/USDT', ''))
            if curr_p is None:
                continue
            # 交易所拿標記價格（Mark Price）算浮動損益、也拿標記價格觸發
            # 止損止盈（見 _create_protection_order 的 workingType=MARK_PRICE），
            # 但 curr_p 是最新成交價（ticker 的 last），兩者本來就有基差。
            # 移動停利要收緊到什麼程度、判斷行情走了多少，必須跟交易所
            # 實際觸發的基準一致，才不會發生「策略覺得沒動，但標記價格
            # 早就達標」的資訊落差——這裡改用標記價格為主，沒有標記價格
            # 時才退回最新成交價。
            mark_p = pos.get("mark_price") or curr_p

            meta = self.position_meta.get(symbol, {})
            side = pos["side"]
            entry_p = pos["entry_price"]
            trend_lock_managed = _is_trend_lock_managed(pos, meta)

            # symbol 還有我們自己在追蹤的限價掛單時，就算交易所那邊已經
            # 部分成交、看起來像「持倉但沒保護單」，也不要插手——這種情況
            # 交給 check_pending_limit_orders()/_finalize_new_position() 統一
            # 處理，避免兩邊搶著建立不一致的止損止盈單。
            if (
                pos.get("sl", 0.0) <= 0
                and str(pos.get("entry_mode") or meta.get("entry_mode") or "").upper()
                    != "CHANNEL_SWING"
                and symbol not in self._orphan_protection_attempted
                and symbol not in self.pending_limit_orders
            ):
                # ✅ 修正 Bug1：先呼叫，成功後才加入集合
                # 原本先 add() 再呼叫：若 _create_orphan_protection 內部 except 靜默失敗，
                # symbol 永遠留在集合裡，裸倉無法再次觸發補建，直到 bot 重啟。
                await self._create_orphan_protection(symbol, pos, meta)
                if meta.get("sl", 0.0) > 0:
                    # 保護單確實建立（meta["sl"] 有值）才標記，失敗時下輪自動重試
                    self._orphan_protection_attempted.add(symbol)

            old_sl = pos.get("sl", 0.0)
            now_ts = time.time()
            # ✅ 最小持倉防火牆：計算已持倉秒數
            _open_ts = float(pos.get("open_timestamp") or meta.get("open_timestamp") or now_ts)
            hold_secs = now_ts - _open_ts
            # 策略型平倉（指標/均線/通道訊號）是否已製過最小持倉秒數
            _strategy_exit_ok = (MIN_HOLD_SEC_FOR_STRATEGY_EXIT <= 0
                                 or hold_secs >= MIN_HOLD_SEC_FOR_STRATEGY_EXIT)

            liq_p = pos.get("liquidation_price", 0.0)
            if liq_p > 0:
                dist_pct = (mark_p - liq_p) / mark_p if side == "LONG" else (liq_p - mark_p) / mark_p
                if dist_pct < 0.05:
                    self.log(f"🚨🚨🚨 [強平警戒] {symbol} {side} 距離強平價僅剩 {dist_pct:.2%}！強平價: {liq_p:.6g}, 當前價: {mark_p:.6g}", "DANGER")

            # Backward compatibility for MomentumCross positions created
            # before the signal carried an explicit trend profit profile.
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

            pnl_pct = (
                (mark_p - entry_p) / entry_p
                if side == "LONG" else (entry_p - mark_p) / entry_p
            )
            stored_highest_pnl = meta.get("highest_pnl_pct")
            highest_pnl = max(
                float(stored_highest_pnl) if stored_highest_pnl is not None else pnl_pct,
                pnl_pct,
            )
            if stored_highest_pnl is None or highest_pnl > float(stored_highest_pnl):
                meta["highest_pnl_pct"] = highest_pnl
                pos["peak_roe"] = highest_pnl
                meta["peak_profit_updated_at"] = now_ts

            # 【三層流水線重構】純數值更新，嚴禁在 update_prices 內部直接執行平倉
            continue
                
            # --- 動態 ATR 防禦錨點計算 (0.75 ATR 邏輯對齊) ---
            atr_val = float(meta.get("atr") or entry_p * 0.015)
            atr_pct = atr_val / entry_p if entry_p > 0 else 0.015
            atr_075 = atr_pct * 0.75
            atr_050 = atr_pct * 0.50
            atr_100 = atr_pct * 1.00
            atr_025 = atr_pct * 0.25
            wave_regime = str(
                pos.get("wave_regime") or meta.get("wave_regime") or ""
            ).upper()
            is_structure_exit_mode = wave_regime in ("RANGE", "TREND")
            is_channel_swing = str(entry_mode or "").upper() == "CHANNEL_SWING"
            if await enforce_hard_stop(self, symbol, curr_p):
                continue
            if is_channel_swing or pos.get("atr_protection_version") in (1, 2):
                if await enforce_atr_protection(self, symbol, curr_p):
                    continue
                continue

            # OUTER_RUN峰谷出現前完全不停利；峰谷出現後等待正式出場期間，
            # 若最高淨利固定回吐1U，才以保護性例外提前平倉。
            outer_run_active = bool(
                pos.get("outer_run_active") or meta.get("outer_run_active")
            )
            if ENABLE_PROFIT_LOCK_USDT and not is_channel_swing and (
                outer_run_active or is_structure_exit_mode
            ):
                qty = float(pos.get("qty") or 0.0)
                notional_value = qty * entry_p
                round_trip_fee = notional_value * TAKER_FEE_RATE * 2.0
                estimated_net_usdt = (
                    pnl_pct * notional_value - round_trip_fee
                    - notional_value * SLIPPAGE_PCT
                )
                peak_net_key = "outer_run_peak_net_usdt"
                peak_net_usdt = max(
                    float(meta.get(peak_net_key) or estimated_net_usdt),
                    estimated_net_usdt,
                )
                meta[peak_net_key] = peak_net_usdt
                giveback_usdt = OUTER_RUN_NET_GIVEBACK_USDT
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
                    and peak_net_usdt - estimated_net_usdt >= giveback_usdt
                ):
                    protect_scope = "OUTER_RUN" if outer_run_protect else "KC峰谷後"
                    await self.close_position(
                        symbol, mark_p,
                        f"{protect_scope}最高淨利回吐{giveback_usdt:.2f}U保護平倉",
                    )
                    continue
            exhaustion_grace = (
                entry_mode in ("EXHAUSTION_SNIPER", "PIVOT_TURN")
                and now_ts - float(pos.get("open_timestamp") or meta.get("open_timestamp") or now_ts)
                < EXHAUSTION_SNIPER_GRACE_SEC
            )
            if exhaustion_grace:
                # Keep the existing entry grace period for strategy exits.
                continue
            # ✅ 策略型平倉防火牆：進場後未滿 MIN_HOLD_SEC_FOR_STRATEGY_EXIT 秒，小心記錄並跳過所有策略型出場
            if not _strategy_exit_ok and (is_structure_exit_mode or is_channel_swing):
                _remaining = MIN_HOLD_SEC_FOR_STRATEGY_EXIT - hold_secs
                if _remaining > 10:  # 僅在超過 10 秒剪剩時印 log，避免散沙訊息
                    self.log(
                        f"⏳ [最小持倉防火牆] {symbol} {side} 進場後 {hold_secs:.0f}秒 "
                        f"未滿 {MIN_HOLD_SEC_FOR_STRATEGY_EXIT:.0f}秒，屯蔽策略型平倉 "
                        f"（剩餘 {_remaining:.0f}秒）",
                        "INFO",
                    )
                continue
            # RANGE／TREND 結構出場交由主引擎；Channel Swing 額外只保留大瀑布防護。
            if is_structure_exit_mode or is_channel_swing:
                # Channel Swing exits exclusively through confirmed opposite
                # KC body break plus next closed-candle confirmation.
                if ENABLE_RAPID_ADVERSE_DROP and not is_channel_swing:
                    prev_p = self._last_ticker_prices.get(symbol)
                    last_cd = self._rapid_drop_cooldown.get(symbol, 0.0)
                    if prev_p and prev_p > 0 and (now_ts - last_cd) > RAPID_DROP_COOLDOWN_SEC:
                        adverse_move = (
                            (prev_p - mark_p) / prev_p
                            if side == "LONG" else (mark_p - prev_p) / prev_p
                        )
                        if adverse_move >= RAPID_ADVERSE_DROP_PCT:
                            self.log(
                                f"⚡ [Channel Swing 大瀑布保護] {symbol} {side} "
                                f"單次 ticker 急速逆向 {adverse_move:.3%}，立即平倉",
                                "DANGER",
                            )
                            self._rapid_drop_cooldown[symbol] = now_ts
                            self._last_ticker_prices[symbol] = mark_p
                            await self.close_position(
                                symbol, mark_p, "Channel Swing 急速逆向大瀑布保護平倉"
                            )
                            continue
                    self._last_ticker_prices[symbol] = mark_p
                continue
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

            # =========================================================================
            # 🚀 階梯式 ATR 動態鎖利 (Live/Testnet Account)
            # =========================================================================
            entry_m = str(pos.get("entry_mode") or meta.get("entry_mode") or "").upper()
            is_channel_swing = entry_m not in ("EXHAUSTION_SNIPER", "PIVOT_TURN")
            
            if is_channel_swing:
                # 📌 0.8 ATR 移保本 觸發檢測
                be_target = float(meta.get("breakeven_trigger_price", 0.0))
                if be_target == 0.0:
                    be_distance = atr_val * 0.8 if atr_val > 0 else entry_p * 0.015
                    be_target = entry_p + be_distance if side == "LONG" else entry_p - be_distance
                    meta["breakeven_trigger_price"] = be_target

                if not meta.get("is_breakeven_moved", False):
                    if (side == "LONG" and curr_p >= be_target) or (side == "SHORT" and curr_p <= be_target):
                        fee_buffer = entry_p * TAKER_FEE_RATE * 2.5
                        new_sl = entry_p + fee_buffer if side == "LONG" else entry_p - fee_buffer
                        # Update SL locally, and send API command to Exchange
                        meta["sl"] = new_sl
                        pos["sl"] = new_sl
                        meta["is_breakeven_moved"] = True
                        pos["is_breakeven_moved"] = True
                        self.log(f"🛡️ [0.8 ATR 移保本] {symbol} {side} 浮盈達標，止損已上調至保本位 {new_sl:.8g}", "INFO")
                        
                        if POSITION_HARD_STOPS_ENABLED and ENABLE_EXCHANGE_INITIAL_STOP_LOSS:
                            close_side_bank = "sell" if side == "LONG" else "buy"
                            try:
                                await self._cancel_all_orders(symbol)
                                await self._create_protection_order(symbol, close_side_bank, "STOP_MARKET", pos["qty"], new_sl)
                            except Exception as e:
                                self.log(f"⚠️ [移保本] API 更新失敗: {e}", "WARNING")

                # 📌 50% Limit TP1 觸發檢測 (1.5 ATR)
                tp1_target = float(meta.get("limit_tp1_price", 0.0))
                if tp1_target == 0.0:
                    tp1_distance = atr_val * 1.5 if atr_val > 0 else entry_p * 0.025
                    tp1_target = entry_p + tp1_distance if side == "LONG" else entry_p - tp1_distance
                    meta["limit_tp1_price"] = tp1_target

                if not meta.get("limit_tp1_filled", False):
                    if (side == "LONG" and curr_p >= tp1_target) or (side == "SHORT" and curr_p <= tp1_target):
                        if await self.partial_close_position(
                            symbol, curr_p, "TAKE_PROFIT_50PCT", fraction=0.5,
                        ):
                            meta["limit_tp1_filled"] = True
                            pos = self.positions.get(symbol)
                            if pos is None:
                                continue
                            pos["is_half_closed"] = True
                            self.save_state()
                        else:
                            self.log(
                                f"POSITION_EXIT_BLOCK symbol={symbol} "
                                "reason=TAKE_PROFIT_50PCT "
                                "authority=TREND_LOCK_OR_EXECUTION_GUARD",
                                "WARNING",
                            )
                        
            # =========================================================================
            # 終極防禦體系：分階段動態防禦系統 (TieredExitManager)
            # =========================================================================
            if "defense_state" not in meta:
                mode = pos.get("entry_context", {}).get("defense_mode", "TREND")
                meta["defense_state"] = PositionDefenseState(
                    entry_price=entry_p,
                    qty=float(pos.get("qty") or 0.0),
                    side=side,
                    snapshot_atr=atr_val if atr_val > 0 else entry_p * 0.015,
                    mode=mode
                )
                if old_sl > 0:
                    meta["defense_state"].current_sl_price = old_sl

            defense_state = meta["defense_state"]
            
            # 使用環境變數或預設參數初始化防禦系統
            # 參數對齊：Stage1=0.75 ATR, Stage2=1.5 ATR, Buffer=0.7 ATR, Stage3=2.5 ATR, Giveback=15%
            from core.services.exits.tiered_exit_manager import TieredExitManager
            exit_manager = TieredExitManager(
                stage1_trigger_atr=0.75,
                stage2_trigger_atr=1.5,
                stage2_buffer_atr=0.7,
                stage3_trigger_atr=2.5,
                stage3_giveback_ratio=0.15,
                fee_buffer_pct=0.001
            )
            
            defense_result = exit_manager.update_tick(defense_state, curr_p)
            
            if defense_result["action"] == "MARKET_EXIT":
                await self.close_position(symbol, curr_p, defense_result["reason"])
                continue
                
            elif defense_result["action"] == "UPDATE_SL":
                new_sl = defense_result["sl_price"]
                # 保留與交易所同步的掛單邏輯
                improves = (
                    new_sl > old_sl + entry_p * 1e-6 if side == "LONG"
                    else old_sl <= 0.0 or new_sl < old_sl - entry_p * 1e-6
                )
                if improves:
                    protection_installed = not ENABLE_EXCHANGE_INITIAL_STOP_LOSS
                    close_side_bank = "sell" if side == "LONG" else "buy"
                    tp_price = float(meta.get("tp") or pos.get("tp") or 0.0)
                    
                    if ENABLE_EXCHANGE_INITIAL_STOP_LOSS:
                        try:
                            # 執行清理：先取消所有舊掛單，確保防禦線乾淨
                            await self._cancel_all_orders(symbol)
                            await self._create_protection_order(
                                symbol, close_side_bank, "STOP_MARKET", pos["qty"], new_sl,
                            )
                            protection_installed = True
                            if tp_price > 0 and not DISABLE_TAKE_PROFIT and not trend_lock_managed:
                                try:
                                    await self._create_protection_order(
                                        symbol, close_side_bank, "TAKE_PROFIT_MARKET",
                                        pos["qty"], tp_price,
                                    )
                                except Exception as tp_exc:
                                    self.log(
                                        f"⚠️ [防禦體系] {symbol} 止損已建立，但 TP 重掛失敗："
                                        f"{type(tp_exc).__name__}: {tp_exc}",
                                        "WARNING",
                                    )
                        except Exception as exc:
                            restored = False
                            if old_sl > 0:
                                try:
                                    await self._create_protection_order(
                                        symbol, close_side_bank, "STOP_MARKET", pos["qty"], old_sl,
                                    )
                                    if tp_price > 0 and not DISABLE_TAKE_PROFIT and not trend_lock_managed:
                                        await self._create_protection_order(
                                            symbol, close_side_bank, "TAKE_PROFIT_MARKET",
                                            pos["qty"], tp_price,
                                        )
                                    restored = True
                                except Exception:
                                    pass
                            self.log(
                                f"⚠️ [防禦體系] {symbol} 保護單更新失敗："
                                f"{type(exc).__name__}: {exc}；"
                                f"{'已恢復原防禦線' if restored else '原防禦線恢復失敗'}",
                                "WARNING" if restored else "DANGER",
                            )
                            
                    if protection_installed:
                        meta["sl"] = new_sl
                        pos["sl"] = new_sl
                        meta["profit_lock_display_sl"] = new_sl
                        pos["profit_lock_display_sl"] = new_sl
                        meta["is_breakeven_moved"] = True
                        pos["is_breakeven_moved"] = True
                        old_sl = new_sl
                        peak_pct = defense_state.highest_pnl_pct
                        self.log(
                            f"🛡️ [{defense_result.get('reason')}] {symbol} 峰值 {peak_pct:.2%}，"
                            f"防禦線棘輪上移至 {new_sl:.6g}",
                            "SUCCESS",
                        )

            # 結構反彈單專用的早期獲利保護。這層獨立於原生 Trailing，
            # 讓 Testnet 與紙上帳戶在小幅浮盈回吐時採取一致行為。
            if ENABLE_EARLY_PROFIT_GUARD and meta.get("profit_profile") == "BOUNCE":
                round_trip_cost_pct = 2 * TAKER_FEE_RATE + SLIPPAGE_PCT
                early_guard_trigger = max(
                    BOUNCE_EARLY_PROFIT_GUARD_TRIGGER_PCT,
                    round_trip_cost_pct,
                )
                early_guard_exit = max(
                    BOUNCE_EARLY_PROFIT_GUARD_EXIT_PCT,
                    round_trip_cost_pct,
                )
                if (
                    highest_pnl >= early_guard_trigger
                    and not meta.get("early_profit_guard_armed")
                ):
                    guard_price = entry_p * (
                        1.0 + early_guard_exit
                        if side == "LONG" else 1.0 - early_guard_exit
                    )
                    protection_installed = not ENABLE_EXCHANGE_INITIAL_STOP_LOSS
                    if ENABLE_EXCHANGE_INITIAL_STOP_LOSS:
                        close_side_guard = "sell" if side == "LONG" else "buy"
                        try:
                            await self._cancel_all_orders(symbol)
                            await self._create_protection_order(
                                symbol, close_side_guard, "STOP_MARKET", pos["qty"], guard_price,
                            )
                            protection_installed = True
                        except Exception as exc:
                            restored = False
                            if old_sl > 0:
                                try:
                                    await self._create_protection_order(
                                        symbol, close_side_guard, "STOP_MARKET", pos["qty"], old_sl,
                                    )
                                    restored = True
                                except Exception:
                                    pass
                            self.log(
                                f"⚠️ [反彈早期獲利保護] {symbol} 保護單建立失敗："
                                f"{type(exc).__name__}: {exc}；"
                                f"{'已恢復原停損' if restored else '原停損恢復失敗，下輪重試'}",
                                "WARNING" if restored else "DANGER",
                            )
                    if protection_installed:
                        meta["early_profit_guard_armed"] = True
                        meta["early_profit_guard_price"] = guard_price
                        meta["sl"] = guard_price
                        meta["is_breakeven_moved"] = True
                        pos["early_profit_guard_price"] = guard_price
                        pos["sl"] = guard_price
                        pos["is_breakeven_moved"] = True
                        mode = "立即掛出 STOP_MARKET" if ENABLE_EXCHANGE_INITIAL_STOP_LOSS else "立即設定本地保護價"
                        self.log(
                            f"🛡️ [反彈早期獲利保護] {symbol} 峰值 {highest_pnl:.4%} 已達"
                            f" {early_guard_trigger:.4%}，{mode} {guard_price:.6g}"
                            f"（回吐至 {early_guard_exit:.4%} 觸發）",
                            "SUCCESS",
                        )
                        # 先讓新保護單穩定存在；下一輪才允許移動止利繼續往
                        # 更有利方向收緊，避免同一輪建立後又立即取消替換。
                        continue
                if meta.get("early_profit_guard_armed") and pnl_pct <= early_guard_exit:
                    trend_hold = pos.get('trend_hold_status') in ('HOLD', 'WARNING')
                    if _strategy_exit_ok and not trend_hold:
                        await self.close_position(symbol, curr_p, "反彈早期獲利保護回吐平倉")
                        continue

            # ── 急速逆向閃崩偵測（Rapid Adverse Drop Guard）──
            # 在單次 ticker 更新周期（約 5 秒）內，若持倉方向屑生急速逆向移動超過門檣
            # 則立即市價平倉，不等 K 線收線，應對閃崩（Flash Crash）行情。
            if ENABLE_RAPID_ADVERSE_DROP:
                prev_p = self._last_ticker_prices.get(symbol)
                last_cd = self._rapid_drop_cooldown.get(symbol, 0.0)
                if prev_p and prev_p > 0 and (now_ts - last_cd) > RAPID_DROP_COOLDOWN_SEC:
                    adverse_move = (
                        (prev_p - curr_p) / prev_p if side == "LONG"
                        else (curr_p - prev_p) / prev_p
                    )
                    if adverse_move >= RAPID_ADVERSE_DROP_PCT:
                        self.log(
                            f"⚡ [閃崩偵測] {symbol} {side} 單次 ticker 周期急速逆向 "
                            f"{adverse_move:.3%}（門檣 {RAPID_ADVERSE_DROP_PCT:.3%}），"
                            f"當機立斷平倉！（前價: {prev_p:.6g} → 現價: {curr_p:.6g}）",
                            "DANGER"
                        )
                        self._rapid_drop_cooldown[symbol] = now_ts
                        self._last_ticker_prices[symbol] = curr_p
                        await self.close_position(symbol, curr_p, "急速逆向閃崩觸發平倉")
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
                    f"🚨 [動態本金防線] {symbol} {side} 毛虧損 "
                    f"{current_loss_usdt:.2f}U 已達本金上限 {max_margin_loss_usdt:.2f}U "
                    f"({MAX_POSITION_MARGIN_LOSS_RATIO:.0%})，強制市價平倉",
                    "DANGER",
                )
                await self.close_position(symbol, curr_p, "動態本金最大虧損門檻觸發")
                continue

            # Retained for an explicitly re-enabled position-stop policy.
            if POSITION_HARD_STOPS_ENABLED and MAX_ACCEPTABLE_LOSS_PCT < 0:
                current_loss_pct = (mark_p - entry_p) / entry_p if side == "LONG" else (entry_p - mark_p) / entry_p
                if current_loss_pct <= MAX_ACCEPTABLE_LOSS_PCT:
                    self.log(
                        f"🚨 [災難止損] {symbol} {side} 虧損 {current_loss_pct:.2%} 已觸碰或超過硬防線 {MAX_ACCEPTABLE_LOSS_PCT:.2%}，強制市價平倉",
                        "DANGER"
                    )
                    await self.close_position(symbol, curr_p, "本地最大虧損門檻觸發")
                    continue

            # 停用交易所初始停損時，old_sl 是純本地觀察線；啟用時則完全
            # 交給交易所 STOP_MARKET 處理，不再需要限價未成交後備。
            # ✅ 修正：穿越觀察線即立即平倉，不再額外等待虧損達標（移除舊的「耐心等待」邏輯）
            if (POSITION_HARD_STOPS_ENABLED
                    and not ENABLE_EXCHANGE_INITIAL_STOP_LOSS and old_sl > 0):
                breached = (
                    (side == "LONG" and mark_p <= old_sl)
                    or (side == "SHORT" and mark_p >= old_sl)
                )
                if breached:
                    current_loss_pct = (mark_p - entry_p) / entry_p if side == "LONG" else (entry_p - mark_p) / entry_p
                    self.log(
                        f"🚨 {symbol} 本地停損觀察線已穿越（標記價 {mark_p:.6f}，觀察線 {old_sl}），"
                        f"虧損 {current_loss_pct:.2%}，觸線即市價平倉",
                        "DANGER",
                    )
                    await self.close_position(symbol, curr_p, "本地最大虧損門檻觸發")
                    continue

            # ── 移動停利 / 原生 Trailing Stop 三階段升級 ──
            high_vol_meme_position = any(
                token in str(symbol).upper()
                for token in ("LOBSTER", "PEPE", "RATS", "CAP", "MEME")
            ) or any(token in str(symbol) for token in ("龙虾", "龍蝦"))
            if ENABLE_TRAILING_STOP and (
                high_vol_meme_position
                or pos.get("outer_run_active") or meta.get("outer_run_active")
            ):
                atr_value = meta.get("atr", entry_p * 0.015)
                atr_pct = atr_value / entry_p if entry_p > 0 else 0.015
                highest_pnl = meta.get("highest_pnl_pct", pnl_pct)
                if pnl_pct > highest_pnl:
                    highest_pnl = pnl_pct
                    meta["highest_pnl_pct"] = highest_pnl
                    meta["peak_profit_updated_at"] = now_ts

                if "peak_profit_updated_at" not in meta:
                    meta["peak_profit_updated_at"] = pos.get("open_timestamp") or now_ts

                # 浮盈換算為 ATR 倍數（無槓桿）
                profit_in_atr = (highest_pnl / atr_pct) if atr_pct > 0 else 0.0
                close_side_trail = "sell" if side == "LONG" else "buy"
                qty_trail = pos["qty"]
                is_high_vol_meme = any(
                    token in str(symbol).upper()
                    for token in ("LOBSTER", "PEPE", "RATS", "CAP", "MEME")
                ) or any(token in str(symbol) for token in ("龙虾", "龍蝦"))
                meme_ratchet_active = bool(is_high_vol_meme and highest_pnl >= 0.05)
                if meme_ratchet_active:
                    # Arm at +5%; move the floor upward by +2% peak-profit
                    # steps while retaining a 3% peak giveback allowance.
                    completed_steps = math.floor((highest_pnl - 0.05) / 0.02 + 1e-12)
                    locked_profit_pct = 0.05 + completed_steps * 0.02 - 0.03
                    ratchet_sl = entry_p * (
                        1.0 + locked_profit_pct if side == "LONG"
                        else 1.0 - locked_profit_pct
                    )
                    ratchet_sl = float(self._price_to_precision(symbol, ratchet_sl))
                    ratchet_improves = (
                        ratchet_sl > old_sl if side == "LONG"
                        else old_sl <= 0.0 or ratchet_sl < old_sl
                    )
                    if ratchet_improves:
                        try:
                            await self._cancel_all_orders(symbol)
                            await self._create_protection_order(
                                symbol, close_side_trail, "STOP_MARKET", qty_trail, ratchet_sl,
                            )
                            meta["sl"] = ratchet_sl
                            pos["sl"] = ratchet_sl
                            pos["profit_lock_display_sl"] = ratchet_sl
                            meta["is_breakeven_moved"] = True
                            pos["is_breakeven_moved"] = True
                            meta["meme_ratchet_step"] = completed_steps
                            self.log(
                                f"📈 [迷因幣階梯鎖利] {symbol} 峰值 {highest_pnl:.2%}，"
                                f"保護至少 {locked_profit_pct:.2%}，止損線 {ratchet_sl}",
                                "SUCCESS",
                            )
                        except Exception as ratchet_error:
                            self.log(
                                f"🚨 [迷因幣階梯鎖利失敗] {symbol}: "
                                f"{type(ratchet_error).__name__}: {ratchet_error}",
                                "DANGER",
                            )

                if meme_ratchet_active:
                    pass  # The stepped STOP_MARKET above is the active protection.
                elif USE_NATIVE_TRAILING_STOP and not high_vol_meme_position:
                    # ── 分段式混合追蹤模式 (Hybrid Trailing Stop) ──
                    # 前段 (< 2.0 ATR)：使用本地保本防守，掛載固定 STOP_MARKET 鎖定保本價
                    # 後段 (>= 3.5 ATR)：升級為 Binance 原生 TRAILING_STOP_MARKET (Tier 2 & Tier 3)
                    current_tier = meta.get("native_trailing_tier", 0)
                    
                    # 1. 前段：本地精準保本 (達 0.6 ATR)
                    # 補償約 0.15% (進出場 Taker 手續費 + 微利)
                    tier1_profit_ready = (
                        pnl_pct >= NET_PROFIT_GUARANTEE_BUFFER + TAKER_FEE_RATE
                    )
                    if (
                        profit_in_atr >= TRAILING_TIER1_TRIGGER_ATR_MULT
                        and tier1_profit_ready
                        and not meta.get("is_breakeven_moved")
                    ):
                        if side == "LONG":
                            breakeven_sl = entry_p * (1.0 + NET_PROFIT_GUARANTEE_BUFFER)
                            new_sl_price = float(self._price_to_precision(symbol, breakeven_sl))
                            if new_sl_price > old_sl:
                                meta["sl"] = new_sl_price
                                pos["sl"] = new_sl_price
                                pos["profit_lock_display_sl"] = new_sl_price
                                meta["is_breakeven_moved"] = True
                                pos["is_breakeven_moved"] = True
                                meta["native_trailing_tier"] = 1
                                self.log(f"🛡️ [本地保本] {symbol} 達到 {profit_in_atr:.1f} ATR 浮盈，止損鎖定在保本價 {new_sl_price}", "SUCCESS")
                                try:
                                    await self._cancel_all_orders(symbol)
                                    await self._create_protection_order(
                                        symbol, close_side_trail, "STOP_MARKET", qty_trail, new_sl_price
                                    )
                                    tp_price = float(meta.get("tp") or pos.get("tp") or 0.0)
                                    if tp_price > 0 and not DISABLE_TAKE_PROFIT and not trend_lock_managed:
                                        await self._create_protection_order(
                                            symbol, close_side_trail, "TAKE_PROFIT_MARKET", qty_trail, tp_price
                                        )
                                except Exception as e:
                                    self.log(f"⚠️ {symbol} 設置本地保本單失敗: {e}", "WARNING")
                        else:  # SHORT
                            breakeven_sl = entry_p * (1.0 - NET_PROFIT_GUARANTEE_BUFFER)
                            new_sl_price = float(self._price_to_precision(symbol, breakeven_sl))
                            if new_sl_price < old_sl or old_sl == 0.0:
                                meta["sl"] = new_sl_price
                                pos["sl"] = new_sl_price
                                pos["profit_lock_display_sl"] = new_sl_price
                                meta["is_breakeven_moved"] = True
                                pos["is_breakeven_moved"] = True
                                meta["native_trailing_tier"] = 1
                                self.log(f"🛡️ [本地保本] {symbol} 達到 {profit_in_atr:.1f} ATR 浮盈，止損鎖定在保本價 {new_sl_price}", "SUCCESS")
                                try:
                                    await self._cancel_all_orders(symbol)
                                    await self._create_protection_order(
                                        symbol, close_side_trail, "STOP_MARKET", qty_trail, new_sl_price
                                    )
                                    tp_price = float(meta.get("tp") or pos.get("tp") or 0.0)
                                    if tp_price > 0 and not DISABLE_TAKE_PROFIT and not trend_lock_managed:
                                        await self._create_protection_order(
                                            symbol, close_side_trail, "TAKE_PROFIT_MARKET", qty_trail, tp_price
                                        )
                                except Exception as e:
                                    self.log(f"⚠️ {symbol} 設置本地保本單失敗: {e}", "WARNING")

                    # 2. 後段：升級至交易所原生毫秒級 Trailing Stop (達 Tier 2 或 Tier 3)
                    target_tier = 0
                    
                    # 猴市時，提早啟動鎖利與極致追蹤
                    is_range_mode = (meta.get("market_mode") == "RANGE" or pos.get("market_mode") == "RANGE")
                    tier3_trigger = TRAILING_TIER3_TRIGGER_ATR_MULT * (0.6 if is_range_mode else 1.0)
                    tier2_trigger = TRAILING_TIER2_TRIGGER_ATR_MULT * (0.6 if is_range_mode else 1.0)
                    
                    if profit_in_atr >= tier3_trigger and current_tier < 3:
                        target_tier = 3
                    elif profit_in_atr >= tier2_trigger and current_tier < 2:
                        target_tier = 2

                    retry_after = float(meta.get("native_trailing_retry_after", 0.0) or 0.0)
                    if target_tier > 0 and now_ts < retry_after:
                        target_tier = 0

                    if target_tier > 0 and not trend_lock_managed:
                        tier_labels = {2: "鎖利", 3: "極致追蹤"}
                        callback_rate = self._compute_callback_rate(
                            atr_pct, target_tier, highest_pnl=highest_pnl
                        )
                        # 升級前先保存一條可立即重建的固定止損。若目前已由
                        # native Tier2 接管（本地 sl=0），就用 Tier2 鎖利價
                        # 作為安全回復；否則沿用現有固定止損。
                        fallback_sl = float(meta.get("sl") or pos.get("sl") or 0.0)
                        if fallback_sl <= 0:
                            locked_distance = atr_value * TRAILING_TIER2_LOCK_ATR_MULT
                            if side == "LONG":
                                fallback_sl = min(
                                    entry_p + locked_distance,
                                    mark_p * (1.0 - 0.001),
                                )
                            else:
                                fallback_sl = max(
                                    entry_p - locked_distance,
                                    mark_p * (1.0 + 0.001),
                                )
                            fallback_sl = float(
                                self._price_to_precision(symbol, fallback_sl)
                            )
                        try:
                            await self._cancel_all_orders(symbol)
                            result = await self._place_native_trailing_stop(
                                symbol,
                                close_side_trail,
                                qty_trail,
                                atr_pct=atr_pct,
                                tier=target_tier,
                                highest_pnl=highest_pnl,
                                activation_price=mark_p,  # 從當前標記價開始即時追蹤
                                is_range_mode=is_range_mode,
                            )
                            actual_callback = result.get("callbackRate", callback_rate)
                            meta["native_trailing_tier"] = target_tier
                            meta["native_trailing_callback"] = actual_callback
                            meta.pop("native_trailing_retry_after", None)
                            # 接管後，清空本地 SL/TP 條件記錄
                            meta["sl"] = 0.0
                            pos["sl"] = 0.0
                            tp_price = float(meta.get("tp") or pos.get("tp") or 0.0)
                            if tp_price > 0 and not DISABLE_TAKE_PROFIT and not trend_lock_managed:
                                await self._create_protection_order(
                                    symbol, close_side_trail, "TAKE_PROFIT_MARKET", qty_trail, tp_price
                                )
                            self.log(
                                f"🎯 [原生 Trailing Tier{target_tier} – {tier_labels[target_tier]}] "
                                f"{symbol} 浮盈 {profit_in_atr:.1f} ATR ({pnl_pct:.2%}) | "
                                f"已取消本地條件單，升級掛載交易所原生 TRAILING_STOP_MARKET (callback={actual_callback}%)",
                                "SUCCESS",
                            )
                        except Exception as e:
                            # 舊保護已被取消；原生掛單失敗時必須立刻補回
                            # 固定止損，並短暫冷卻避免每輪反覆撤掛。
                            meta["native_trailing_retry_after"] = now_ts + 60.0
                            restored = False
                            try:
                                if fallback_sl > 0:
                                    await self._create_protection_order(
                                        symbol,
                                        close_side_trail,
                                        "STOP_MARKET",
                                        qty_trail,
                                        fallback_sl,
                                    )
                                    meta["sl"] = fallback_sl
                                    pos["sl"] = fallback_sl
                                    restored = True
                            except Exception as restore_exc:
                                self.log(
                                    f"🚨 {symbol} 原生 Trailing 失敗後固定止損也恢復失敗: "
                                    f"{type(restore_exc).__name__}: {restore_exc}",
                                    "DANGER",
                                )
                            restore_status = "已恢復" if restored else "未能恢復"
                            self.log(
                                f"⚠️ {symbol} 升級掛載原生 Trailing Stop (Tier{target_tier}) 失敗: "
                                f"{type(e).__name__}: {e} | 固定止損{restore_status}",
                                "WARNING" if restored else "DANGER",
                            )

                else:
                    # ── 路徑 B：舊版百分比制輪詢移動止利（Testnet / fallback）──
                    # 逆勢承接單（MA7_ContrarianBottomBuy）用更早/更低的觸發
                    # 門檻，一旦有利潤就盡快接手保護，不限制往上空間。
                    configured_trigger = (
                        CONTRARIAN_TRAILING_TRIGGER_PCT if meta.get("is_contrarian_bottom_buy")
                        else 0.05 if high_vol_meme_position
                        else TRAILING_TRIGGER_PCT
                    )
                    initial_risk = float(pos.get("initial_risk") or meta.get("initial_risk") or 0.0)
                    risk_pct = initial_risk / entry_p if entry_p > 0 else 0.0
                    # 有明確 initial_risk 的新單直接用 R 倍數啟動。
                    # 固定百分比只供缺少風險資料的舊單使用，否則窄止損單
                    # 會在 1.5R 已分批後，剩餘倉仍未獲 trailing 保護。
                    trailing_trigger = (
                        configured_trigger if high_vol_meme_position
                        else risk_pct * TRAILING_TRIGGER_R_MULT
                        if risk_pct > 0 else configured_trigger
                    )
                    trailing_callback = (
                        0.03 if high_vol_meme_position
                        else max(TRAILING_CALLBACK_PCT, risk_pct * TRAILING_CALLBACK_R_MULT)
                        if risk_pct > 0 else TRAILING_CALLBACK_PCT
                    )
                    if highest_pnl >= trailing_trigger:
                        if side == "LONG":
                            trail_sl = entry_p * (1.0 + highest_pnl - trailing_callback)
                            npg_floor = entry_p * (1.0 + NET_PROFIT_GUARANTEE_BUFFER)
                            trail_sl = max(trail_sl, npg_floor)
                            new_sl_price = float(self._price_to_precision(symbol, trail_sl))
                            if new_sl_price > old_sl:
                                meta["sl"] = new_sl_price
                                pos["sl"] = new_sl_price
                                pos["profit_lock_display_sl"] = new_sl_price
                                meta["is_breakeven_moved"] = True
                                pos["is_breakeven_moved"] = True
                                self.log(f"📈 [移動止利] {symbol} 無槓桿利潤峰值 {highest_pnl:.4%}，止利線推至 {new_sl_price}（回吐 {trailing_callback:.4%} 平倉）", "SUCCESS")
                                try:
                                    await self._cancel_all_orders(symbol)
                                    await self._create_protection_order(
                                        symbol, close_side_trail, "STOP_MARKET", qty_trail, new_sl_price
                                    )
                                    tp_price = float(meta.get("tp") or pos.get("tp") or 0.0)
                                    if tp_price > 0 and not DISABLE_TAKE_PROFIT and not trend_lock_managed:
                                        await self._create_protection_order(
                                            symbol, close_side_trail, "TAKE_PROFIT_MARKET", qty_trail, tp_price
                                        )
                                except Exception as e:
                                    self.log(f"⚠️ {symbol} 更新移動止利單失敗: {e}", "WARNING")
                        else:  # SHORT
                            trail_sl = entry_p * (1.0 - highest_pnl + trailing_callback)
                            npg_ceiling = entry_p * (1.0 - NET_PROFIT_GUARANTEE_BUFFER)
                            trail_sl = min(trail_sl, npg_ceiling)
                            new_sl_price = float(self._price_to_precision(symbol, trail_sl))
                            if new_sl_price < old_sl or old_sl == 0.0:
                                meta["sl"] = new_sl_price
                                pos["sl"] = new_sl_price
                                pos["profit_lock_display_sl"] = new_sl_price
                                meta["is_breakeven_moved"] = True
                                pos["is_breakeven_moved"] = True
                                self.log(f"📉 [移動止利] {symbol} 無槓桿利潤峰值 {highest_pnl:.4%}，止利線推至 {new_sl_price}（回吐 {trailing_callback:.4%} 平倉）", "SUCCESS")
                                try:
                                    await self._cancel_all_orders(symbol)
                                    await self._create_protection_order(
                                        symbol, close_side_trail, "STOP_MARKET", qty_trail, new_sl_price
                                    )
                                    tp_price = float(meta.get("tp") or pos.get("tp") or 0.0)
                                    if tp_price > 0 and not DISABLE_TAKE_PROFIT and not trend_lock_managed:
                                        await self._create_protection_order(
                                            symbol, close_side_trail, "TAKE_PROFIT_MARKET", qty_trail, tp_price
                                        )
                                except Exception as e:
                                    self.log(f"⚠️ {symbol} 更新移動止利單失敗: {e}", "WARNING")


            if ENABLE_24H_TIME_FILTER and (time.time() - pos.get("open_timestamp", time.time())) >= 86400:
                await self.close_position(symbol, curr_p, "時間過濾 (24h 無效震盪離場)")
                continue

            self.position_meta[symbol] = meta
            # 閃崩偵測：更新此週期的價格快照，供下一輪計算逆向幅度
            self._last_ticker_prices[symbol] = curr_p

        self.save_state()
        return self.unrealized_pnl


    async def _create_orphan_protection(self, symbol: str, pos: dict, meta: dict) -> None:
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(symbol):
            for source in (pos, meta):
                source.update(
                    sl=0.0, stop_loss=0.0, stop_loss_price=0.0,
                    atr_sl=0.0, initial_sl=0.0, initial_risk=0.0,
                    tp=0.0, take_profit_price=0.0,
                    trailing_stop_price=0.0,
                )
            return
        side = pos["side"]
        entry_p = pos["entry_price"]
        atr = meta.get("atr") or entry_p * 0.015
        sl_distance, tp_distance = compute_sl_tp_distance(entry_p, atr)
        if POSITION_HARD_STOPS_ENABLED and side == "LONG":
            sl_price = float(self._price_to_precision(symbol, entry_p - sl_distance)) if not DISABLE_STOP_LOSS else 0.0
        elif POSITION_HARD_STOPS_ENABLED:
            sl_price = float(self._price_to_precision(symbol, entry_p + sl_distance)) if not DISABLE_STOP_LOSS else 0.0
        else:
            sl_price = 0.0
        if side == "LONG":
            tp_price = float(self._price_to_precision(symbol, entry_p + tp_distance)) if not DISABLE_TAKE_PROFIT else 0.0
        else:
            tp_price = float(self._price_to_precision(symbol, entry_p - tp_distance)) if not DISABLE_TAKE_PROFIT else 0.0
        if POSITION_HARD_STOPS_ENABLED and not DISABLE_STOP_LOSS:
            sl_price = cap_stop_loss_to_margin_risk(entry_p, side, sl_price, pos["leverage"])
            sl_price = float(self._price_to_precision(symbol, sl_price))
        close_side = "sell" if side == "LONG" else "buy"
        try:
            await self._cancel_all_orders(symbol)
            if POSITION_HARD_STOPS_ENABLED and ENABLE_EXCHANGE_INITIAL_STOP_LOSS:
                await self._create_protection_order(
                    symbol, close_side, "STOP_MARKET", pos["qty"], sl_price,
                )
            if not DISABLE_TAKE_PROFIT and not _is_trend_lock_managed(pos, meta):
                await self._create_protection_order(symbol, close_side, "TAKE_PROFIT_MARKET", pos["qty"], tp_price)
            meta["sl"] = sl_price
            meta["tp"] = 0.0
            meta["atr_tp"] = 0.0
            meta["atr"] = atr
            self.position_meta[symbol] = meta
            self.save_state()
            sl_msg = (
                f"SL={sl_price}"
                if POSITION_HARD_STOPS_ENABLED and ENABLE_EXCHANGE_INITIAL_STOP_LOSS
                else "逐筆硬止損停用"
            )
            tp_msg = f" TP={tp_price}" if not DISABLE_TAKE_PROFIT else " (已停用初始止利)"
            self.log(
                f"🔧 [補建保護] {symbol} 偵測到缺少保護資料，已建立 {sl_msg}{tp_msg}",
                "WARNING",
            )
        except Exception as exc:
            self.log(
                f"⚠️ {symbol} 補建保護單失敗：{type(exc).__name__}: {exc}",
                "WARNING",
            )

    async def _restore_exchange_initial_stops(self) -> bool:
        """啟用交易所初始停損後，替重啟前的既有持倉重建硬停損。

        position_meta 會跨重啟保留 SL，但先前若以本地觀察線模式開倉，交易所
        並沒有對應條件單。啟動時先核對既有 STOP，再只補缺少的硬止損，避免
        撤除仍有效的保護單。已升級原生
        trailing 的部位不動，避免把鎖利單降級回初始固定停損。
        """
        if not POSITION_HARD_STOPS_ENABLED or not ENABLE_EXCHANGE_INITIAL_STOP_LOSS:
            return True
        restoration_ok = True
        for symbol, pos in list(self.positions.items()):
            from core.services.lobster_5m_policy import lobster_5m_policy_enabled
            if lobster_5m_policy_enabled(symbol):
                continue
            if staged_enabled(pos, self.position_meta.get(symbol, {})):
                # The staged dispatcher/transport owns all exits and protection.
                continue
            meta = self.position_meta.get(symbol, {})
            managed_by_trend_lock = _is_trend_lock_managed(pos, meta)
            try:
                normal_orders = await self.exchange.fetch_open_orders(symbol)
                algo_orders = await self.exchange.request(
                    "openAlgoOrders", "fapiPrivate", "GET",
                    {"symbol": self._raw_symbol(symbol)},
                )
                has_native_stop = any(
                    self._protection_type_from_order(order) == "SL"
                    for order in normal_orders
                ) or any(
                    self._protection_type_from_order(order) == "SL"
                    and str(order.get("algoStatus") or "WORKING").upper() == "WORKING"
                    for order in (algo_orders or [])
                )
                if has_native_stop:
                    continue
                sl_price = float(
                    (
                        meta.get("initial_sl") or meta.get("atr_sl")
                        or pos.get("initial_sl") or pos.get("atr_sl")
                    ) if managed_by_trend_lock else (
                        meta.get("sl") or pos.get("sl")
                    ) or 0.0
                )
                if sl_price <= 0:
                    entry = float(pos.get("entry_price") or 0.0)
                    atr = float(
                        pos.get("entry_atr") or meta.get("entry_atr")
                        or pos.get("atr") or meta.get("atr") or 0.0
                    )
                    if entry > 0 and atr > 0:
                        sl_price = entry - 3.0 * atr if pos["side"] == "LONG" else entry + 3.0 * atr
                if not math.isfinite(sl_price) or sl_price <= 0:
                    restoration_ok = False
                    self.log(
                        f"🚨 {symbol} 無有效硬止損價格或 ATR，禁止新進場",
                        "DANGER",
                    )
                    continue
                close_side = "sell" if pos["side"] == "LONG" else "buy"
                sl_price = cap_stop_loss_to_margin_risk(
                    pos["entry_price"], pos["side"], sl_price, pos["leverage"]
                )
                sl_price = float(self._price_to_precision(symbol, sl_price))
                order = await self._create_protection_order(
                    symbol, close_side, "STOP_MARKET", pos["qty"], sl_price,
                )
                if meta.get("channel_cross_lock"):
                    meta["channel_lock_algo_id"] = order.get("algoId") or order.get("id")
                    self.save_state()
                tp_price = 0.0 if managed_by_trend_lock else float(
                    meta.get("tp") or pos.get("tp") or 0.0
                )
                if tp_price > 0 and not DISABLE_TAKE_PROFIT and not managed_by_trend_lock:
                    await self._create_protection_order(
                        symbol, close_side, "TAKE_PROFIT_MARKET", pos["qty"], tp_price,
                    )
                self.log(
                    f"🔧 [啟動保護遷移] {symbol} 已依既有 SL={sl_price} 重建交易所硬停損",
                    "WARNING",
                )
            except Exception as exc:
                restoration_ok = False
                self.log(
                    f"🚨 {symbol} 啟動時重建交易所硬停損失敗：{type(exc).__name__}: {exc}",
                    "DANGER",
                )
        return restoration_ok

    async def _ensure_markets(self) -> None:
        if not self._markets_loaded:
            await self.exchange.load_markets()
            self._markets_loaded = True

    async def _remove_channel_native_exits(self, symbol):
        """Remove only native TP/trailing exits; retain exchange hard stops."""
        if not await self._cancel_trend_lock_native_profit_exits({symbol}):
            raise RuntimeError(
                f"{symbol} native TP/trailing cleanup could not be verified"
            )

    async def _cancel_trend_lock_native_profit_exits(
        self, symbols: Optional[set[str]] = None,
    ) -> bool:
        """Cancel bypassing native TP/trailing exits while retaining hard stops."""
        ok = True
        managed_symbols = (
            set(symbols) if symbols is not None
            else set(self.positions) | set(self.position_meta)
        )
        for symbol in managed_symbols:
            position = self.positions.get(symbol, {})
            meta = self.position_meta.get(symbol, {})
            entry_mode = str(
                position.get("entry_mode") or meta.get("entry_mode") or ""
            ).upper()
            managed = _is_trend_lock_managed(position, meta)
            if not managed:
                continue
            try:
                for order in await self.exchange.fetch_open_orders(symbol):
                    if not self._is_native_profit_exit_order(order):
                        continue
                    order_id = order.get("id")
                    if not order_id:
                        raise RuntimeError("managed native TP has no order ID")
                    await self.exchange.cancel_order(order_id, symbol)
                algo_orders = await self.exchange.request(
                    "openAlgoOrders", "fapiPrivate", "GET",
                    {"symbol": self._raw_symbol(symbol)},
                )
                for order in algo_orders or []:
                    if not self._is_native_profit_exit_order(order):
                        continue
                    if str(order.get("algoStatus") or "WORKING").upper() != "WORKING":
                        continue
                    algo_id = order.get("algoId") or order.get("id")
                    if not algo_id:
                        raise RuntimeError("managed native TP algo has no ID")
                    await self.exchange.request(
                        "algoOrder", "fapiPrivate", "DELETE",
                        {"symbol": self._raw_symbol(symbol), "algoId": algo_id},
                    )
                normal_after = await self.exchange.fetch_open_orders(symbol)
                algo_after = await self.exchange.request(
                    "openAlgoOrders", "fapiPrivate", "GET",
                    {"symbol": self._raw_symbol(symbol)},
                )
                normal_tp = [
                    order for order in normal_after
                    if self._is_native_profit_exit_order(order)
                ]
                algo_tp = [
                    order for order in (algo_after or [])
                    if self._is_native_profit_exit_order(order)
                    and str(order.get("algoStatus") or "WORKING").upper() == "WORKING"
                ]
                if normal_tp or algo_tp:
                    raise RuntimeError("managed native TP remains active after cancel")
            except Exception as exc:
                ok = False
                self.log(
                    f"TREND_LOCK_NATIVE_EXIT_CLEANUP_FAILED symbol={symbol}: "
                    f"{type(exc).__name__}: {exc}; entry disabled until verified",
                    "DANGER",
                )
        if ok:
            self.log("TREND_LOCK_NATIVE_EXIT_CLEANUP_VERIFIED", "INFO")
        return ok

    async def _cancel_all_orders(self, symbol: str) -> None:
        try:
            await self.exchange.cancel_all_orders(to_binance_usdm_symbol(symbol))
        except Exception:
            pass
        try:
            await self.exchange.request(
                "algoOpenOrders",
                "fapiPrivate",
                "DELETE",
                {"symbol": self._raw_symbol(symbol)},
            )
        except Exception:
            pass

    async def _create_protection_order(
        self, symbol: str, side: str, order_type: str, qty: float, trigger_price: float,
    ) -> dict:
        """建立交易所條件單；停損使用 STOP_MARKET，觸發後直接市價平倉。"""
        params = {
            "algoType": "CONDITIONAL",
            "symbol": self._raw_symbol(symbol),
            "side": side.upper(),
            "quantity": self._amount_to_precision(symbol, qty),
            "triggerPrice": self._price_to_precision(symbol, trigger_price),
            "reduceOnly": "true",
            "workingType": "MARK_PRICE",
        }
        params["type"] = order_type
        return await self.exchange.request("algoOrder", "fapiPrivate", "POST", params)

    @staticmethod
    def _compute_callback_rate(atr_pct: float, tier: int, highest_pnl: float = None, is_range_mode: bool = False) -> float:
        """根據進場時的 ATR% 與最高浮盈動態計算 Binance TRAILING_STOP_MARKET 的 callbackRate (%)。

        公式：base = atr_pct * 100 * NATIVE_TRAILING_ATR_RATE_FACTOR
        再依各 Tier 的上下限 clamp。

        安全防護：如果傳入最高浮盈 highest_pnl，則 callbackRate 不得超過最高浮盈的 40% (即最高利潤回吐不得超過 40%)，
        確保即使在小浮盈觸發時，扣除雙邊手續費與滑價後依然維持保本或微利，絕不轉虧。
        """
        base = atr_pct * 100.0 * NATIVE_TRAILING_ATR_RATE_FACTOR
        if is_range_mode:
            base *= 0.5  # 猴市時回調比例直接減半，把利潤鎖得更緊
            
        if tier == 1:
            rate = max(NATIVE_TRAILING_TIER1_CALLBACK_MIN,
                       min(NATIVE_TRAILING_TIER1_CALLBACK_MAX, base))
        elif tier == 2:
            rate = max(NATIVE_TRAILING_TIER2_CALLBACK_MIN,
                       min(NATIVE_TRAILING_TIER2_CALLBACK_MAX, base))
        else:  # Tier 3
            rate = max(NATIVE_TRAILING_TIER3_CALLBACK_MIN,
                       min(NATIVE_TRAILING_TIER3_CALLBACK_MAX, base))

        # ── 安全閥：回調幅度限制在最高浮盈的 40% 以內 (猴市限制在 30%) ──
        if highest_pnl is not None and highest_pnl > 0:
            max_allowed_callback = highest_pnl * 100.0 * (0.3 if is_range_mode else 0.4)
            rate = min(rate, max_allowed_callback)

        # Binance 限制：0.1 ~ 5.0，最多 1 位小數
        return round(max(0.1, min(5.0, rate)), 1)

    async def _place_native_trailing_stop(
        self,
        symbol: str,
        close_side: str,
        qty: float,
        atr_pct: float,
        tier: int,
        highest_pnl: float = None,
        activation_price: float = None,
        is_range_mode: bool = False,
    ) -> dict:
        """下 Binance 原生 TRAILING_STOP_MARKET 訂單。

        由交易所伺服器端以毫秒精度即時追蹤最高/最低標記價格，機器人斷線也
        不影響追蹤與觸發。callbackRate 由 ATR% 與最高浮盈動態計算（Tier1 最寬、Tier3 最緊）。

        activation_price（可選）：當標記價格達到此價位後才開始追蹤。
        """
        callback_rate = self._compute_callback_rate(atr_pct, tier, highest_pnl=highest_pnl, is_range_mode=is_range_mode)
        params = {
            "algoType": "CONDITIONAL",
            "symbol": self._raw_symbol(symbol),
            "side": close_side.upper(),
            "type": "TRAILING_STOP_MARKET",
            "quantity": self._amount_to_precision(symbol, qty),
            "callbackRate": callback_rate,
            "reduceOnly": "true",
            "workingType": "MARK_PRICE",
        }
        if activation_price is not None:
            params["activationPrice"] = self._price_to_precision(
                symbol, activation_price
            )
        result = await self.exchange.request(
            "algoOrder", "fapiPrivate", "POST", params
        )
        return {"result": result, "callbackRate": callback_rate}

    async def _send_order(self, symbol, order_type, side, qty, price=None, params=None,
                          *, entry_context=None):
        """Single create-order boundary; only reduce-only exits bypass entry checks."""
        from core.config import TRADING_ENABLED, DRY_RUN
        if not TRADING_ENABLED or DRY_RUN:
            self.log(f"🛡️ [DRY_RUN / TRADING_DISABLED] 攔截下單: {symbol} {side} {order_type} qty={qty}", "WARNING")
            return {
                "id": f"dry_run_{int(time.time() * 1000)}",
                "status": "closed",
                "filled": qty,
                "amount": qty,
                "price": price or 0.0,
                "side": side,
                "symbol": symbol,
            }
        from core.services.entry_firewall import validate_account_entry
        params = dict(params or {})
        is_reduce = (params.get('reduceOnly') in (True, 'true', 'TRUE')
                     or params.get('closePosition') in (True, 'true', 'TRUE'))
        if not is_reduce:
            if side not in ('buy', 'sell'):
                raise ValueError('[FORBIDDEN_ENTRY] Invalid order side')
            from core.services.entry_contract import dual_timeframe_entry_problem
            entry_side = 'LONG' if side == 'buy' else 'SHORT'
            dual_timeframe_problem = dual_timeframe_entry_problem(
                entry_side,
                self,
                symbol,
                entry_context,
            )
            if dual_timeframe_problem:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] DUAL_TIMEFRAME_ENTRY: "
                    + dual_timeframe_problem
                )
            await validate_account_entry(
                self, symbol, entry_side, entry_context)
            params['_entry_context'] = dict(entry_context or {})
        return await self.exchange.create_order(symbol, order_type, side, qty, price, params)

    async def _emergency_flatten(self, symbol: str, side: str, qty: float) -> None:
        close_side = "sell" if side == "LONG" else "buy"
        try:
            await self._send_order(
                symbol,
                "market",
                close_side,
                qty,
                None,
                {"reduceOnly": True},
            )
        except Exception as exc:
            self.log(
                f"🚨 {symbol} 保護單建立失敗且緊急平倉也失敗："
                f"{type(exc).__name__}: {exc}",
                "DANGER",
            )
            raise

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
    ) -> bool:
        """市價進場（手動下單、或任何需要立即成交的路徑用這個）。
        訊號驅動的回調進場改用 place_limit_entry()，見下方。"""
        from core.config import ENTRY_SUBMISSION_ENABLED, TRADING_ENABLED, DRY_RUN, CLOSE_ONLY_MODE
        if not TRADING_ENABLED and not DRY_RUN:
            self.log(f"🛡️ [TRADING_DISABLED] 阻斷開倉: {symbol} {side} (目前為純觀測模式)", "WARNING")
            return False
        if CLOSE_ONLY_MODE:
            self.log(f"🛡️ [CLOSE_ONLY_MODE] 阻斷開倉: {symbol} {side} (只准平倉)", "WARNING")
            return False
        if not ENTRY_SUBMISSION_ENABLED:
            self.log(
                f"ENTRY_GATE {symbol} BLOCKED_ENTRY_SUBMISSION_DISABLED",
                "WARNING",
            )
            return False
        import time
        from core.gates.central_entry_gate import CentralEntryGate
        from core.services.order_audit_trail import OrderAuditTrail

        entry_context = dict(entry_context or {})
        is_authority_entry = entry_context.get("entry_authority") in {
            "WAIT", "KC2BAR",
        }
        from core.services.post_exit_reentry_guard import (
            same_1m_exit_lock_problem,
        )
        exit_bar_problem = same_1m_exit_lock_problem(
            self, symbol, now_ms=int(time.time() * 1000),
        )
        if exit_bar_problem:
            self.log(
                f"ENTRY_GATE {symbol} {exit_bar_problem}",
                "WARNING",
            )
            return False
        try:
            await asyncio.sleep(0.5)
            await self._sync_exchange_balance()
        except Exception as balance_error:
            self.log(
                f"[SKIP] 餘額同步失敗，阻止開倉 {symbol}: {type(balance_error).__name__}: {balance_error}",
                "ERROR",
            )
            return False
        entry_context["account_balance"] = float(self.get_wallet_balance())
        signal_id = entry_context.get("signal_id") or CentralEntryGate.generate_signal_id(symbol, side, str(reason or "OPEN"))
        entry_context["signal_id"] = signal_id
        entry_method_authority = entry_context.get("entry_method_authority")
        outer_pivot_authorized = False
        if entry_method_authority:
            from core.services.entry_methods import KC_OUTER_PIVOT_REVERSAL, revalidate_entry_method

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
            outer_pivot_authorized = entry_method_authority == KC_OUTER_PIVOT_REVERSAL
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

        is_ui_force_manual = bool(
            entry_context.get("manual_entry") in (True, "true", "TRUE")
            or entry_context.get("is_manual") in (True, "true", "TRUE")
            or str(entry_context.get("source") or "").upper() == "MANUAL"
            or str(reason or "").upper().startswith("手動開倉")
            or str(reason or "").upper() == "MANUAL"
        )
        if not is_ui_force_manual and eval_frame is None:
            self.log(
                f"ENTRY_MATH_GATE {symbol} BLOCKED_ENTRY_MATH_SNAPSHOT_UNAVAILABLE",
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
                    for k in ("direction_override", "is_agile_trigger", "is_cross_mid", "entry_type", "strategy_mode", "allow_kc_internal", "is_v_shape_recovery", "is_v_shape_breakdown", "is_peak_valley_inflection", "is_pv_flip", "pv_flip_bar_id", "pv_flip_origin_exit_reason", "pv_flip_watch_state", "frame_5m"):
                        if k in entry_context:
                            eval_frame.attrs[k] = _wrap_frame_ref(entry_context[k]) if k == "frame_5m" else entry_context[k]

                    # 微觀動能突破 (Momentum Override) 豁免機制
                    try:
                        last_k = eval_frame.iloc[-1]
                        prev_k = eval_frame.iloc[-2] if len(eval_frame) >= 2 else last_k
                        c_atr = float(last_k.get("atr", 0.0) or (float(last_k["close"]) * 0.01))
                        c_mid = float(last_k.get("kc_middle", last_k["close"]))
                        m3_c = float(last_k.get("ma3", last_k["close"]))
                        m3_p = float(prev_k.get("ma3", m3_c))
                        is_v_recovery = bool(
                            float(last_k["close"]) > c_mid
                            and m3_c > m3_p
                            and float(last_k["close"]) > float(last_k["open"])
                            and (float(last_k["close"]) - float(last_k["open"])) >= 0.4 * c_atr
                        )
                        is_v_breakdown = bool(
                            float(last_k["close"]) < c_mid
                            and m3_c < m3_p
                            and float(last_k["close"]) < float(last_k["open"])
                            and (float(last_k["open"]) - float(last_k["close"])) >= 0.4 * c_atr
                        )
                        if (side == "LONG" and is_v_recovery) or (side == "SHORT" and is_v_breakdown):
                            eval_frame.attrs["is_v_shape_recovery"] = is_v_recovery
                            eval_frame.attrs["is_v_shape_breakdown"] = is_v_breakdown
                    except Exception:
                        pass
                is_bar_forming = False
                if isinstance(eval_frame, pd.DataFrame) and len(eval_frame) > 0:
                    is_bar_forming = not bool(eval_frame.iloc[-1].get("is_closed", True))

                gate_res = CentralEntryGate.verify_and_authorize(
                    symbol=symbol,
                    side=side,
                    price=price,
                    klines_or_snapshot=eval_frame,
                    signal_id=signal_id,
                    source=str(entry_context.get("source") or reason),
                    allow_intrabar=bool(is_bar_forming and entry_context.get("intrabar_authorized")),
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
                    if entry_context.get("raise_on_direction_lock") and "DIRECTION_LOCK" in str(gate_res.reason):
                        raise RuntimeError(f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} {gate_res.reason} 嚴禁逆勢開單！")
                    return False
                entry_context["_central_gate_passed"] = True
        else:
            entry_context["_central_gate_passed"] = True
            if is_ui_force_manual:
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
        _is_wild_swing_source = (
            str(entry_context.get("entry_mode") or "").upper() == "WILD_SWING"
            or entry_context.get("source") in ("WILD_SWING_1M", "UNIFIED_PIPELINE")
        )
        if not is_manual_request and not _is_wild_swing_source:
            provider = getattr(self, "entry_frame_provider", None)
            if callable(provider) and entry_context.get("entry_gate_frame") is None:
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
            entry_context.get("is_manual") in [True, "true", "TRUE"]
            or entry_context.get("manual_entry") in [True, "true", "TRUE"]
            or entry_context.get("source") == "MANUAL"
            or reason == "MANUAL"
        )
        is_wild_swing = (
            str(entry_context.get("entry_mode") or "").upper() == "WILD_SWING"
            or entry_context.get("source") in ("WILD_SWING_1M", "UNIFIED_PIPELINE")
        )
        if is_manual and not is_wild_swing:
            # Manual fills enter the same bot-managed Channel Swing lifecycle
            # as positions opened by strategy signals.
            entry_context.update({
                "entry_mode": "CHANNEL_SWING",
                "manual_entry": True,
                "managed_by_bot": True,
            })
        elif is_wild_swing:
            entry_context["managed_by_bot"] = True

        from core.services.math_execution_gate import validate_entry_at_execution
        math_allowed, math_reason = await validate_entry_at_execution(
            self, symbol, side, entry_context, execution_price=price,
        )
        if not math_allowed:
            self.log(
                f"ENTRY_MATH_GATE {symbol} BLOCKED_FINAL_ENTRY:{math_reason}",
                "WARNING",
            )
            return False

        if not is_manual and not is_authority_entry:
            if (
                symbol in self.positions
                or symbol in self.pending_limit_orders
                or symbol in self.closing_lock
            ):
                return False

            # =========================================================================
            # 【第 0 層：方向總開關物理硬核驗 (Direction Master Lock)】
            # 賣空若 ma3_curr > kc_middle 或 ma3_curr > ma3_prev，強制阻斷！
            # 開多若 ma3_curr < kc_middle 或 ma3_curr < ma3_prev，強制阻斷！
            # =========================================================================
            check_frame = (
                entry_context.get("entry_gate_frame")
                if entry_context.get("entry_gate_frame") is not None
                else entry_context.get("frame")
            )
            if check_frame is None and hasattr(self, "entry_frame_provider") and callable(self.entry_frame_provider):
                try:
                    check_frame = self.entry_frame_provider(symbol)
                    if hasattr(check_frame, "__await__"):
                        check_frame = await check_frame
                except Exception:
                    check_frame = None

            from core.services.entry_contract import (
                automatic_entry_kc_structure_problem,
                post_close_reentry_problem,
            )
            structure_problem = automatic_entry_kc_structure_problem(
                side, check_frame, entry_context, reason,
                account=self, symbol=symbol,
            )
            if structure_problem:
                self.log(
                    f"[攔截開單] KC 整體處於水平箱體或三軌未同步，放棄進場 "
                    f"{symbol} {side}: {structure_problem}",
                    "WARNING",
                )
                return False
            post_close_problem = post_close_reentry_problem(
                self,
                symbol,
                side,
                check_frame,
                frame_15m=entry_context.get("frame_15m"),
                entry_context=entry_context,
                reason=reason,
            )
            if post_close_problem:
                self.log(
                    f"POST_CLOSE_REENTRY_BLOCK {symbol} {side}: {post_close_problem}",
                    "WARNING",
                )
                return False

            if check_frame is not None:
                from core.gates.direction_master_lock import extract_direction_metrics_from_frame
                metrics = extract_direction_metrics_from_frame(check_frame)
                if metrics:
                    m5_c = metrics["ma5_curr"]
                    m5_p = metrics["ma5_prev"]
                    kc_m = metrics["kc_middle"]
                    kc_m_p = metrics.get("kc_middle_prev")
                    side_up = side.upper()

                    # 🛑 規則：KC 通道中軌斜率一票否決 (物理硬阻斷；已驗證之峰谷轉向與條件式反手例外放行)
                    pv_override = bool(entry_context.get("is_peak_valley_inflection"))
                    pv_flip_verified = False
                    if entry_context.get("is_pv_flip"):
                        from core.services.low_latency_exit import verify_pv_flip_entry_authority
                        pv_flip_verified = verify_pv_flip_entry_authority(
                            check_frame, side=side_up, live_price=price, context=entry_context, symbol=symbol,
                        )
                    if kc_m_p is not None and math.isfinite(kc_m_p) and not outer_pivot_authorized and not pv_override and not pv_flip_verified:
                        if side_up == "SHORT" and kc_m >= kc_m_p:
                            err_msg = f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} KC 通道中軌斜率走平或向上 (kc_mid={kc_m:.6f} >= prev={kc_m_p:.6f})，未明確向下 100% 嚴禁開空！"
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False
                        elif side_up == "LONG" and kc_m <= kc_m_p:
                            err_msg = f"🛑 [DIRECTION_LOCK_BLOCK] {symbol} KC 通道中軌斜率走平或向下 (kc_mid={kc_m:.6f} <= prev={kc_m_p:.6f})，未明確向上 100% 嚴禁開多！"
                            self.log(err_msg, "CRITICAL")
                            if entry_context.get("raise_on_direction_lock"):
                                raise RuntimeError(err_msg)
                            return False

                    is_meme_contract = any(k in str(symbol).upper() for k in ("LOBSTER", "PEPE", "CAP", "MEME")) or any(k in str(symbol) for k in ("龙虾", "龍蝦"))
                    is_override = bool(
                        entry_context.get("direction_override")
                        or outer_pivot_authorized
                        or pv_override
                        or pv_flip_verified
                        or entry_context.get("is_swing_pivot")
                        or entry_context.get("allow_kc_internal")
                        or is_meme_contract
                    )

                    if pv_flip_verified:
                        pass  # 條件式反手已通過獨立數學複驗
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

            target_action = f"OPEN_{side.upper()}"
            last_trade = getattr(self, "last_closed_trades", {}).get(symbol)

            # =========================================================================
            # 【第一層：同方向重新進場冷卻鎖】防止剛平倉同方向秒進場（例如平空後 48 秒再次開空）
            # 不允許 EMA_CROSS 或 allow_flip 繞過！
            # =========================================================================
            from core.services.reverse_entry_cooldown_lock import (
                check_same_direction_reentry_cooldown,
                is_profit_lock_reason,
            )
            cooldown_seconds = 120.0
            if last_trade and is_profit_lock_reason(last_trade.get("reason")):
                cooldown_seconds = 0.0
                self.log(
                    f"🔓 [PROFIT_LOCK_REENTRY] {symbol} 前一筆平倉為鎖利出場 ({last_trade.get('reason')})，豁免 120s 同向冷卻 (cooldown=0s)",
                    "INFO",
                )
            gate_frame = entry_context.get("entry_gate_frame")
            gate_quote = entry_context.get("entry_gate_quote", price)
            from core.symbol_aliases import is_meme_breakout_symbol
            if is_meme_breakout_symbol(symbol) and gate_frame is not None:
                try:
                    from core.gates.master_gate_funnel import (
                        MasterGateFunnel,
                        market_snapshot_from_frame,
                    )

                    market_snapshot = market_snapshot_from_frame(
                        gate_frame, symbol, float(gate_quote),
                    )
                    if MasterGateFunnel.has_valid_priority_entry(
                        market_snapshot, side.upper(),
                    ):
                        cooldown_seconds = 0.0
                except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError) as exc:
                    self.log(
                        f"[SAME_DIRECTION_COOLDOWN] {symbol} priority re-entry check failed closed: {exc}",
                        "WARNING",
                    )
            same_dir_allowed, same_dir_reason = check_same_direction_reentry_cooldown(
                target_action=target_action,
                last_closed_trade=last_trade,
                cooldown_seconds=cooldown_seconds,
            )
            if not same_dir_allowed:
                self.log(
                    f"🛡️ [SAME_DIRECTION_COOLDOWN] {symbol} {same_dir_reason} -> 強制阻斷同向重進",
                    "WARNING",
                )
                return False

            # =========================================================================
            # 【第二層：行情資料新鮮度檢查】驗證最新確認收盤 K 棒時間戳是否過期
            # =========================================================================
            gate_frame = entry_context.get("entry_gate_frame")
            if gate_frame is not None and hasattr(gate_frame, "empty") and not gate_frame.empty:
                try:
                    from core.services.reverse_entry_cooldown_lock import check_closed_candle_freshness
                    timeframe_ms = int(entry_context.get("entry_timeframe_ms") or 60_000)
                    last_bar = gate_frame.iloc[-1]
                    stamp = float(last_bar.get("timestamp", 0))
                    if stamp > 0:
                        fresh, fresh_reason = check_closed_candle_freshness(
                            last_candle_timestamp_ms=stamp,
                            timeframe_ms=timeframe_ms,
                            timestamp_is_open_time=True,
                        )
                        if not fresh:
                            self.log(
                                f"🛡️ [DATA_FRESHNESS_GATE] {symbol} {fresh_reason} -> 拒絕過期行情開倉",
                                "WARNING",
                            )
                            return False
                except Exception as ex:
                    self.log(f"⚠️ [DATA_FRESHNESS_GATE] {symbol} 檢查異常: {ex}", "WARNING")

            # =========================================================================
            # 【第三層：反向開單冷卻鎖】防止剛平倉立即反向開單（多轉空、空轉多冷卻與大趨勢確認）
            # =========================================================================
            is_ema_cross_entry = (
                str(entry_context.get("entry_source", "")).startswith("EMA_CROSS")
                or entry_context.get("allow_flip") is True
                or "BREAKOUT" in str(entry_context.get("candidate_signal_type", ""))
                or "CONTINUATION" in str(entry_context.get("candidate_signal_type", ""))
                or "REVERSAL" in str(entry_context.get("candidate_signal_type", "")).upper()
                or "PIVOT" in str(entry_context.get("candidate_signal_type", "")).upper()
                or "PEAK" in str(entry_context.get("candidate_signal_type", "")).upper()
                or "VALLEY" in str(entry_context.get("candidate_signal_type", "")).upper()
                or "FLIP" in str(entry_context.get("candidate_signal_type", "")).upper()
                or any(k in str(reason).upper() for k in ("REVERSAL", "PIVOT", "PEAK", "VALLEY", "FLIP"))
                or bool(entry_context.get("intrabar_authorized"))
            )
            if not is_ema_cross_entry:
                frame_provider = getattr(self, "channel_exit_frame_provider", None)
                frame = frame_provider(symbol) if callable(frame_provider) else getattr(self, "_channel_exit_frames", {}).get(symbol)
                from core.services.reverse_entry_cooldown_lock import evaluate_reverse_cooldown_guard
                cooldown_allowed, _, cooldown_reason = evaluate_reverse_cooldown_guard(
                    symbol, target_action, price, last_trade, frame,
                )
                if not cooldown_allowed:
                    self.log(
                        f"🛡️ [REVERSE_COOLDOWN_LOCK] {symbol} {cooldown_reason} -> 強制阻斷反手開倉",
                        "WARNING",
                    )
                    return False

        if (
            not is_manual
            and entry_context.get("entry_authority") != "WAIT"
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
                        or entry_context.get("_entry_method_validated")
                        or entry_context.get('allow_kc_internal')
                        or entry_context.get('is_cross_mid')
                        or entry_context.get('strategy_mode') == 'AGILE_MOMENTUM'
                        or entry_context.get('entry_type') == 'SWING_PIVOT'
                        or entry_context.get('entry_type') == 'CROSS_MID'
                    ))
                    or climax_flip or top_waterfall_flip or is_ema_cross_entry or code in (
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
                        'PIVOT' in str(entry_context.get('entry_type') or '').upper()
                        or 'FLIP' in str(entry_context.get('entry_type') or '').upper()
                        or 'CROSS' in str(entry_context.get('entry_type') or '').upper()
                        or 'SWING' in str(entry_context.get('entry_type') or '').upper()
                        or any(k in str(reason).upper() for k in ('PIVOT', 'FLIP', 'CROSS', 'SWING'))
                        or any(k in str(entry_context.get('candidate_signal_type') or '').upper() for k in ('PIVOT', 'FLIP', 'CROSS', 'SWING'))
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
                prev_bar_m3 = float(prev_bar.get("ma5", ma5_val)) if len(snapshot["candles"]) >= 2 else ma5_val
                bar_c = float(current_bar.get("close", price))
                bar_o = float(current_bar.get("open", price))

                if side == "LONG":
                    if ma5_val <= prev_bar_m3:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 當前未向上(ma5={ma5_val} <= prev={prev_bar_m3})，嚴禁開多！", 'CRITICAL')
                        raise RuntimeError(f"MA5 未向上，嚴禁開多！ma5={ma5_val} <= prev={prev_bar_m3}")
                    if not (swing_pivot_override or direction_override):
                        if ma5_val < kc_middle:
                            self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 位於中軌下方(ma5={ma5_val} < kc_middle={kc_middle})，嚴禁開多！", 'CRITICAL')
                            raise RuntimeError(f"MA5 位於中軌下方，嚴禁開多！ma5={ma5_val} < kc_middle={kc_middle}")
                        if ma5_val < ma15_val:
                            self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 位於慢線下方(ma5={ma5_val} < ma15={ma15_val})，嚴禁開多！", 'CRITICAL')
                            raise RuntimeError(f"MA5 位於慢線下方，嚴禁開多！ma5={ma5_val} < ma15={ma15_val}")
                    if bar_c <= bar_o:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] 當前 K 棒非實體陽線(close={bar_c} <= open={bar_o})，嚴禁開多！", 'CRITICAL')
                        raise RuntimeError(f"當前 K 棒非實體陽線，嚴禁開多！close={bar_c} <= open={bar_o}")
                elif side == "SHORT":
                    if ma5_val >= prev_bar_m3:
                        self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 當前未向下(ma5={ma5_val} >= prev={prev_bar_m3})，嚴禁開空！", 'CRITICAL')
                        raise RuntimeError(f"MA5 未向下，嚴禁開空！ma5={ma5_val} >= prev={prev_bar_m3}")
                    if not (swing_pivot_override or direction_override):
                        if ma5_val > kc_middle:
                            self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 位於中軌上方(ma5={ma5_val} > kc_middle={kc_middle})，嚴禁開空！", 'CRITICAL')
                            raise RuntimeError(f"MA5 位於中軌上方，嚴禁開空！ma5={ma5_val} > kc_middle={kc_middle}")
                        if ma5_val > ma15_val:
                            self.log(f"🛑 [ABSOLUTE_PHYSICAL_BLOCK] MA5 位於慢線上方(ma5={ma5_val} > ma15={ma15_val})，嚴禁開空！", 'CRITICAL')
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

            require_ma5_ma15_entry_gates(
                entry_context.get("entry_gate_frame"),
                side,
                quote=entry_context.get("entry_gate_quote", price),
                is_manual=True,
            )
            # Manual orders skip strategy-signal validation but still require
            # the hard MA entry gates and normal account/exchange checks.
            entry_decision = {}
        else:
            from core.services.entry_firewall import validate_account_entry
            entry_decision = await validate_account_entry(self, symbol, side, entry_context)
            if entry_context.get("entry_authority") in {"WAIT", "KC2BAR"}:
                price = float(entry_decision["price"])
                atr = float(entry_decision["entry_atr"])
        structural_stop = entry_decision.get('initial_sl')

        # 最後一道防線：不管呼叫端邏輯有沒有正確擋住，訊號分數低於
        # MIN_OPEN_SIGNAL_SCORE 一律拒絕下單。手動下單（signal_score 為
        # None）不受影響，這只針對訊號驅動的自動開倉。
        if signal_score is not None and signal_score < MIN_OPEN_SIGNAL_SCORE:
            self.log(
                f"🛑 {symbol} 訊號分數 {signal_score} 低於 {MIN_OPEN_SIGNAL_SCORE} 分下限，拒絕開倉",
                "WARNING",
            )
            return False
        # 下單金額為 0（或負數）時，qty 算出來也會是 0，若直接送進
        # exchange.amount_to_precision() 會被交易所丟出精度例外，這個
        # 例外沒有包在 try/except 裡，會一路往上炸穿整個主迴圈（實測
        # DOGE/USDT 這筆就是這樣：MIN_SCORE_THRESHOLD 調到 65 但
        # POSITION_SIZE_TIERS 最低檔還停在 70，65~69 分的訊號算出來的
        # amount_usdt 直接是 0，主迴圈每輪都在同一個地方反覆炸掉）。
        # 在這裡提前擋掉，用原本就有的「金額/精度不足」警告取代未捕捉例外。
        if amount_usdt <= 0:
            self.log(f"🛑 {symbol} 下單金額為 0，拒絕開倉", "WARNING")
            return False
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        lobster_policy_active = lobster_5m_policy_enabled(symbol)
        if lobster_policy_active:
            entry_context.pop("lobster_1m_kc_exit_state_v1", None)
            entry_context.pop("lobster_intrabar_exit_state_v1", None)
            entry_context.pop("highest_price", None)
            entry_context.pop("lowest_price", None)
        entry_mode = str(dict(entry_context or {}).get("entry_mode") or "").upper()
        if entry_mode == "CHANNEL_SWING":
            if not valid_entry_atr(atr):
                self.log(f"ENTRY_GATE {symbol} WAIT_INVALID_ENTRY_ATR", "WARNING")
                return False
            try:
                initialize_atr_protection({'entry_mode': 'CHANNEL_SWING'}, price, side, atr,
                                          initial_stop=structural_stop)
            except (ValueError, TypeError):
                return False
            tp = 0.0
        elif entry_mode == "WILD_SWING":
            if not sl or sl <= 0.0:
                atr_v = atr if atr > 0 else price * 0.015
                sl = (price - 3.0 * atr_v) if side == "LONG" else (price + 3.0 * atr_v)
            tp = 0.0
        else:
            try:
                validate_sl_tp_pair(price, side, sl, tp)
            except ValueError as exc:
                self.log(f"🛑 {symbol} 進場前 SL/TP 驗證失敗：{exc}", "WARNING")
                return False
        if lobster_policy_active:
            sl = 0.0
            tp = 0.0
        await self._ensure_markets()
        leverage = leverage or (
            get_signal_leverage(symbol, signal_score)
            if signal_score is not None
            else get_leverage(symbol)
        )
        order_side = "buy" if side == "LONG" else "sell"
        close_side = "sell" if side == "LONG" else "buy"
        from core.services.order_sizing import calculate_order_qty, raw_order_qty
        try:
            raw_qty = float(raw_order_qty(amount_usdt, leverage, price))
            qty = calculate_order_qty(self.exchange, symbol, amount_usdt, leverage, price)
        except Exception as exc:
            self.log(f'[ORDER_SIZE_REJECT] symbol={symbol} margin={amount_usdt} leverage={leverage} price={price} {type(exc).__name__}: {exc}', 'ERROR')
            raise
        notional = amount_usdt * leverage
        self.log(
            f"🧮 [資金換算] {symbol} | 本金保證金={amount_usdt:.4f}U, 槓桿={leverage}x, "
            f"名義價值={notional:.4f}U, 價格={price:.6g}, 計算數量={raw_qty:.4f}, 交易所精度數量={qty}",
            "INFO"
        )
        if qty <= 0:
            self.log(f"🛑 {symbol} 下單數量低於交易所最小精度", "WARNING")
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

        # ──【下單前最終物理防呆鎖 (Pre-Order Guard)】──
        # 在送出市價單至交易所前的最後一刻，重新比對最新報價與當前 K 棒開盤價
        _guard_frame = entry_context.get("frame")
        if _guard_frame is None:
            _guard_frame = entry_context.get("entry_gate_frame")
        if _guard_frame is None:
            _guard_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)

        from core.services.lobster_5m_policy import (
            lobster_5m_policy_enabled,
            lobster_5m_state_entry_authorized,
        )
        _lobster_entry_context = (entry_context or {}).get("meta") or (entry_context or {})
        _lobster_verified_entry = bool(
            lobster_5m_policy_enabled(symbol)
            and lobster_5m_state_entry_authorized(
                _lobster_entry_context.get("lobster_3m1m_state_entry")
                or _lobster_entry_context.get("lobster_5m_state_entry"),
                side,
                frame_1m=_guard_frame,
                frame_3m=_lobster_entry_context.get("frame_3m"),
                quote=price,
                symbol=symbol,
            )
        )

        from core.services.entry_contract import (
            automatic_entry_kc_structure_problem,
            post_close_reentry_problem,
        )
        wait_authority_entry = (
            (entry_context or {}).get("entry_authority") == "WAIT"
        )
        structure_problem = (
            None
            if _lobster_verified_entry or wait_authority_entry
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
            self.log(
                f"[攔截開單] KC 整體處於水平箱體或三軌未同步，放棄進場 "
                f"{symbol} {side}: {structure_problem}",
                "WARNING",
            )
            return False
        post_close_problem = (
            None
            if _lobster_verified_entry or wait_authority_entry
            else post_close_reentry_problem(
                self,
                symbol,
                side,
                _guard_frame,
                frame_15m=(entry_context or {}).get("frame_15m"),
                entry_context=entry_context,
                reason=reason,
            )
        )
        if post_close_problem:
            self.log(
                f"POST_CLOSE_REENTRY_BLOCK {symbol} {side}: {post_close_problem}",
                "WARNING",
            )
            return False

        from core.services.entry_contract import entry_candle_color_problem
        _is_manual_ctx = bool(
            isinstance(entry_context, dict)
            and (
                entry_context.get("manual_entry") in (True, "true", "TRUE")
                or str(entry_context.get("source") or "").upper() == "MANUAL"
            )
        )
        color_problem = (
            None
            if _is_manual_ctx or _lobster_verified_entry or (entry_context or {}).get("entry_authority") == "WAIT"
            else entry_candle_color_problem(
                _guard_frame, price, side.upper(), symbol=symbol,
            )
        )
        if color_problem:
            self.log(f"ENTRY_CANDLE_COLOR_VETO {symbol} {side}: {color_problem}", "CRITICAL")
            return False

        try:
            await self._prepare_leverage(symbol, leverage)
            order_params = {"newOrderRespType": "RESULT"}
            authority_client_order_id = (
                entry_context.get("entry_client_order_id")
                or entry_context.get("wait_client_order_id")
            )
            if authority_client_order_id:
                order_params["newClientOrderId"] = str(authority_client_order_id)
            elif is_d0:
                order_params["newClientOrderId"] = client_order_id
            # ──【全鏈路審計階段 3：下單入口二次校驗與分發】──
            OrderAuditTrail.record_order_dispatch(
                symbol=symbol,
                side=side,
                signal_id=signal_id,
                amount_usdt=amount_usdt,
                leverage=leverage,
                quote_price=price,
                in_position=symbol in self.positions,
                account=self,
            )

            entry_order = await self._send_order(
                symbol,
                "market",
                order_side,
                qty,
                None,
                order_params,
                entry_context=entry_context,
            )
            execution_price = float(entry_order.get("average") or price)

            # Every market entry must be confirmed from an exchange order receipt
            # before we create local position state or consume its trend cycle.
            # RESULT responses can still be partial/open, regardless of entry type.
            try:
                filled_qty = float(entry_order.get("filled") or 0.0)
                requested_qty = float(entry_order.get("amount") or qty)
            except (TypeError, ValueError, OverflowError):
                filled_qty = None
                requested_qty = None
            status = str(entry_order.get("status") or "").lower()
            terminal_statuses = {
                "closed", "filled", "canceled", "cancelled", "expired", "rejected",
            }
            if status not in terminal_statuses:
                try:
                    order_id = entry_order.get("id")
                    if order_id:
                        try:
                            await self.exchange.cancel_order(order_id, symbol)
                        except (ccxt.NetworkError, ccxt.ExchangeError) as exc:
                            self.log(
                                f"ENTRY_REMAINDER_CANCEL_UNCONFIRMED {symbol}: "
                                f"{type(exc).__name__}: {exc}", "DANGER",
                            )
                        entry_order = await self.exchange.fetch_order(order_id, symbol)
                    elif authority_client_order_id:
                        entry_order = await self.exchange.fetch_order(
                            None, symbol,
                            {"origClientOrderId": authority_client_order_id},
                        )
                    else:
                        raise RuntimeError("entry receipt has no exchange order identifier")
                    status = str(entry_order.get("status") or "").lower()
                    filled_qty = float(entry_order.get("filled") or 0.0)
                    requested_qty = float(entry_order.get("amount") or qty)
                    execution_price = float(entry_order.get("average") or execution_price)
                except Exception as exc:
                    status = "unconfirmed"
                    filled_qty = None
                    self.log(
                        f"ENTRY_ORDER_RECONCILIATION_UNCONFIRMED {symbol}: "
                        f"{type(exc).__name__}: {exc}", "DANGER",
                    )
            confirmed_fill_qty = _confirmed_market_entry_fill(entry_order, qty)
            self.wait_entry_execution[symbol] = {
                    "order_id": entry_order.get("id"),
                    "status": status,
                    "filled_qty": filled_qty,
                    "requested_qty": requested_qty,
            }
            if (
                confirmed_fill_qty is None
            ):
                if is_d0:
                    self.d0_quarantine_state[symbol] = True
                    self.save_state()
                await self.refresh(force=True)
                return False
            qty = confirmed_fill_qty
            # Only publish the exchange receipt after reconciliation. Never log
            # the requested amount as a fill when the exchange has not confirmed it.
            OrderAuditTrail.record_exchange_return(
                symbol=symbol,
                side=side,
                signal_id=signal_id,
                order_id=entry_order.get("id"),
                status=status,
                filled_qty=filled_qty,
                avg_price=execution_price,
                account=self,
            )
        except Exception as exc:
            import ccxt
            is_definitive = False
            msg = str(exc)
            if isinstance(exc, (ccxt.InsufficientFunds,)):
                is_definitive = True
            elif isinstance(exc, ccxt.InvalidOrder):
                if "-1013" in msg and ("MIN_NOTIONAL" in msg or "LOT_SIZE" in msg):
                    is_definitive = True
            elif isinstance(exc, ccxt.ExchangeError):
                if "-2010" in msg and "New order rejected." in msg:
                    is_definitive = True
                elif "ReduceOnly Order is rejected" in msg or "Position Side Not Exists" in msg:
                    is_definitive = True

            if is_d0:
                self.d0_in_flight_state.pop(symbol, None)
                if is_definitive:
                    self.d0_failed_state[symbol] = d0_event_id
                else:
                    self.d0_quarantine_state[symbol] = True
                self.save_state()

            self.log(
                f"🛑 Binance Demo Trading 開倉失敗 {symbol}："
                f"{type(exc).__name__}: {exc} (Definitive={is_definitive})",
                "DANGER",
            )
            await self.refresh(force=True)
            return False

        if is_d0:
            entry_context["actual_fill_price"] = execution_price

        success = await self._finalize_new_position(
            symbol, side, execution_price, qty, price, sl, tp, reason, atr,
            leverage, signal_score, close_side, entry_order.get("id"), amount_usdt,
            entry_context=entry_context, structural_stop=structural_stop,
        )
        if success:
            # ──【全鏈路審計階段 5：持倉狀態同步】──
            OrderAuditTrail.record_position_sync(
                symbol=symbol,
                side=side,
                signal_id=signal_id,
                actual_positions=self.positions,
                account=self,
            )
        return success

    async def _prepare_leverage(self, symbol: str, leverage: int) -> None:
        # 強制逐倉保證金模式：專案從沒設定過保證金模式，代表可能一直用帳戶
        # 預設的全倉——全倉下一筆爆倉會吃掉整個帳戶保證金，不只該筆本金，
        # 直接打破 MAX_SLOTS/TRADE_AMOUNT_USDT「每筆只賭固定金額」的風控
        # 假設。已經是 ISOLATED 時 Binance 會回錯誤（-4046 No need to change
        # margin type），單純忽略即可，不影響下單流程。
        try:
            await self.exchange.set_margin_mode(
                "ISOLATED", to_binance_usdm_symbol(symbol),
            )
        except Exception:
            pass
        await self.exchange.set_leverage(
            leverage, to_binance_usdm_symbol(symbol),
        )

    async def _finalize_new_position(
        self,
        symbol: str,
        side: str,
        execution_price: float,
        qty: float,
        price_ref: float,
        sl: float,
        tp: float,
        reason: str,
        atr: float,
        leverage: int,
        signal_score,
        close_side: str,
        entry_order_id,
        amount_usdt: float,
        entry_context: dict = None,
        structural_stop: float = None,
    ) -> bool:
        """開倉單成交後的收尾：建立SL/TP保護單、寫入meta、記錄交易。
        market（open_position）與 limit（place_limit_entry 成交後）兩條
        路徑共用，避免重複程式碼。price_ref 是原本規劃進場的參考價（市價
        單是訊號當下價、限價單是掛單目標價），sl/tp 距離以它為基準換算，
        再套用到實際成交價上，讓成交價比預期更好時，止損止盈距離維持
        原本規劃的寬度，不會因為成交價落差而跟著偏移。"""
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled

        lobster_policy_active = lobster_5m_policy_enabled(symbol)
        try:
            if structural_stop is not None:
                sign = 1 if side == 'LONG' else -1
                if sign * (execution_price-structural_stop) <= 0:
                    await self._emergency_flatten(symbol, side, qty)
                    self.log('PEAK_TROUGH_STOP_CROSSED_AT_FILL', 'WARNING')
                    return False
            entry_context = {
                key: value for key, value in dict(entry_context or {}).items()
                if key in ENTRY_CONTEXT_KEYS
            }
            entry_mode = str(entry_context.get("entry_mode") or "").upper()
            is_channel_swing = entry_mode == "CHANNEL_SWING"
            is_wild_swing = entry_mode == "WILD_SWING"
            if (is_channel_swing or is_wild_swing
                    or bool(entry_context.get("managed_by_bot"))
                    or entry_context.get("entry_phase") == "D0_STRUCTURE_BREAK"):
                tp = 0.0
            else:
                try:
                    validate_sl_tp_pair(execution_price, side, sl, tp)
                except ValueError as exc:
                    self.log(f"🛑 {symbol} 進場後 SL/TP 驗證失敗：{exc}", "WARNING")
                    return False

            if entry_context.get("entry_phase") == "D0_STRUCTURE_BREAK":
                self.d0_in_flight_state.pop(symbol, None)
                self.d0_consumed_state[symbol] = entry_context["d0_event_id"]
                self.save_state()
            is_exhaustion_sniper = entry_context.get("entry_mode") in ("EXHAUSTION_SNIPER", "PIVOT_TURN")
            sl_distance = abs(price_ref - sl)
            tp_distance = abs(tp - price_ref)
            adjusted_sl = (
                execution_price - sl_distance if side == "LONG"
                else execution_price + sl_distance
            )
            adjusted_tp = (
                execution_price + tp_distance if side == "LONG"
                else execution_price - tp_distance
            )
            if is_exhaustion_sniper:
                adjusted_sl = execution_price * (
                    1.0 - EXHAUSTION_SNIPER_STOP_LOSS_PCT
                    if side == "LONG"
                    else 1.0 + EXHAUSTION_SNIPER_STOP_LOSS_PCT
                )
            # Ensure SL sits on correct side and respect a minimum distance
            if is_wild_swing:
                atr_value = atr if atr > 0 else execution_price * 0.015
                target_sl = sl if (sl and sl > 0) else ((execution_price - 3.0 * atr_value) if side == "LONG" else (execution_price + 3.0 * atr_value))
                sl_price = float(self._price_to_precision(symbol, target_sl))
                if not DISABLE_STOP_LOSS:
                    sl_price = cap_stop_loss_to_margin_risk(execution_price, side, sl_price, leverage)
                    sl_price = float(self._price_to_precision(symbol, sl_price))
            elif is_channel_swing and (DISABLE_STOP_LOSS or not sl or sl <= 0):
                sl_price = 0.0
            elif not DISABLE_STOP_LOSS or is_exhaustion_sniper:
                atr_value = atr if atr > 0 else execution_price * 0.015
                min_dist = max(price_ref * MIN_SL_DISTANCE_PCT, atr_value * STOP_LOSS_MULTIPLIER)
                if side == "LONG":
                    if adjusted_sl >= execution_price - 1e-12:
                        adjusted_sl = execution_price - min_dist
                else:
                    if adjusted_sl <= execution_price + 1e-12:
                        adjusted_sl = execution_price + min_dist
                sl_price = float(self._price_to_precision(symbol, adjusted_sl))
            else:
                sl_price = 0.0
            if not is_channel_swing and not is_wild_swing and not DISABLE_STOP_LOSS and not is_exhaustion_sniper:
                sl_price = cap_stop_loss_to_margin_risk(execution_price, side, sl_price, leverage)
                sl_price = float(self._price_to_precision(symbol, sl_price))
            structure_exit_only = str(entry_context.get("wave_regime") or "").upper() in ("RANGE", "TREND")
            tp_price = (
                float(self._price_to_precision(symbol, adjusted_tp))
                if not DISABLE_TAKE_PROFIT and not structure_exit_only else 0.0
            )
            if entry_context.get("initial_sl") is not None:
                entry_context["initial_sl"] = sl_price
                entry_context["initial_risk"] = abs(execution_price - sl_price)
            if is_channel_swing:
                anchored = {
                    'entry_mode': 'CHANNEL_SWING',
                    'entry_phase': entry_context.get('entry_phase'),
                }
                initialize_atr_protection(anchored, execution_price, side, atr, initial_stop=structural_stop)
                sl_price, tp_price = anchored['sl'], anchored['tp']
                if entry_context.get('entry_phase') == 'EXTREME_CLIMAX_FLIP':
                    sl_price = float(self._price_to_precision(symbol, sl_price))
                    entry_context['initial_sl'] = sl_price
                    entry_context['initial_risk'] = abs(execution_price - sl_price)
            atr_value = atr if atr > 0 else execution_price * 0.015
            try:
                # 限價單成交後，這裡跟主迴圈/網頁輪詢都可能同時偵測到「這個
                # symbol 有持倉但還沒保護單」而觸發 _create_orphan_protection，
                # 兩邊可能疊出重複的止損止盈單。先清一次掛單，確保接下來建的
                # 是唯一一組，不管是不是搶輸了孤兒保護機制一步。
                await self._cancel_all_orders(symbol)
                if (not lobster_policy_active
                        and POSITION_HARD_STOPS_ENABLED and ENABLE_EXCHANGE_INITIAL_STOP_LOSS
                        and sl_price > 0):
                    await self._create_protection_order(
                        symbol, close_side, "STOP_MARKET", qty, sl_price,
                    )
                if (not lobster_policy_active
                        and not (is_channel_swing or is_wild_swing)
                        and not bool(entry_context.get("manual_entry"))
                        and not bool(entry_context.get("managed_by_bot"))
                        and not bool(entry_context.get("trend_lock_managed"))
                        and not DISABLE_TAKE_PROFIT and not structure_exit_only):
                    await self._create_protection_order(
                        symbol, close_side, "TAKE_PROFIT_MARKET", qty, tp_price
                    )
            except Exception:
                await self._cancel_all_orders(symbol)
                try:
                    await self._emergency_flatten(symbol, side, qty)
                except Exception:
                    # ✅ 修正 Bug3：緊急平倉也失敗時，清除 position_meta 的 sl 記錄，
                    # 確保 update_positions() 下輪偵測到 sl=0 後由孤兒保護機制接手重建。
                    # 若不清除：refresh() 會從 meta 把舊 sl 帶入 pos，
                    # 孤兒偵測的 pos["sl"] <= 0 條件不成立，裸倉永久缺乏保護。
                    self.position_meta.pop(symbol, None)
                raise

            fee = qty * execution_price * TAKER_FEE_RATE
            from core.services.exits.hard_stop_service import NEW_POSITION_LOSS_POLICY

            if not POSITION_HARD_STOPS_ENABLED or lobster_policy_active:
                for key in ("sl", "stop_loss", "atr_sl", "initial_sl", "initial_risk"):
                    entry_context.pop(key, None)
                entry_context.update(
                    sl=0.0, stop_loss=0.0, atr_sl=0.0,
                    initial_sl=0.0, initial_risk=0.0,
                )
            entry_context["position_loss_policy"] = NEW_POSITION_LOSS_POLICY
            meta = {
                "sl": sl_price,
                "tp": tp_price,
                "atr": atr_value,
                "open_timestamp": time.time(),
                "open_time": get_taipei_now_str(),
                "reason": reason,
                "signal_score": signal_score,
                "trend_lock_state": {"side": side, "outer_rail_touched": False},
                **entry_context,
            }
            if is_channel_swing:
                initialize_atr_protection(meta, execution_price, side, atr, initial_stop=structural_stop)
                sl_price, tp_price = meta["sl"], meta["tp"]
                entry_context.update({key: meta[key] for key in
                                      ("entry_atr", "atr_sl", "atr_tp", "atr_protection_version",
                                       "initial_sl", "initial_risk")})
            if not POSITION_HARD_STOPS_ENABLED:
                sl_price = 0.0
                meta.update(
                    sl=0.0, stop_loss=0.0, atr_sl=0.0,
                    initial_sl=0.0, initial_risk=0.0,
                )
            if lobster_policy_active:
                meta["highest_price"] = float(execution_price)
                meta["lowest_price"] = float(execution_price)
            self.position_meta[symbol] = meta
            from core.services.post_exit_reentry_guard import (
                record_lobster_reentry_fill,
            )
            record_lobster_reentry_fill(
                self, symbol, side, entry_context,
            )
            # 「金額」用實際成交的 qty×成交價÷槓桿算，不要直接沿用呼叫端
            # 傳入的 amount_usdt（原本打算下的預算）——限價單部分成交時
            # （見 check_pending_limit_orders/cancel_pending_limit 的部分
            # 成交路徑），真正吃到的 qty 會比預算算出來的量少，此時若照
            # 舊寫法把 amount_usdt 原封不動記錄下去，開倉那筆金額會跟平倉
            # 時用真實 qty 反推的金額對不上（實測 SUI/USDT 07/29 03:20 這筆
            # 差了 6.12 USDT），讓人誤以為部位沒平乾淨。
            actual_margin = abs(execution_price * qty) / max(leverage, 1)
            self.trades.insert(0, {
                "id": int(time.time() * 1000),
                "time": get_taipei_now_str("%m/%d %H:%M:%S"),
                "symbol": symbol,
                "action": f"OPEN_{side}",
                "side": side,
                "price": round(execution_price, 8),
                "qty": qty,
                "amount": round(actual_margin, 8),
                "fee": round(fee, 4),
                "pnl": 0.0,
                "status": "OPEN",
                "leverage": leverage,
                "signal_score": signal_score,
                "reason": reason,
                "sl": sl_price,
                "tp": tp_price,
                # monitoring fields
                **({
                    "projected_net_rr": (lambda rp: (compute_net_reward_risk(execution_price, sl_price, rp)[0] if rp and rp > 0 else None))(float(entry_context.get("bounce_target_pct") or entry_context.get("profit_room_pct") or 0.0)),
                    "profit_room_pct": float(entry_context.get("profit_room_pct") or entry_context.get("bounce_target_pct") or 0.0),
                } if entry_context else {}),
                "exchange_order_id": entry_order_id,
                **entry_context,
            })
            from core.services.exits.trend_lock import claim_filled_trend_cycle
            claim_filled_trend_cycle(
                self, symbol, side,
                str(entry_context.get("trend_cycle_key") or ""),
                str(entry_context.get("trend_cycle_timeframe") or "60000ms"),
            )
            await self.refresh(force=True)
            self.log(
                f"🚀 Binance Demo Trading 開倉成功 [{side}] {symbol} @ "
                f"{execution_price:.6f} ({leverage}x，單筆硬止損已停用，TP={tp_price})",
                "SUCCESS",
            )
            return True
        except Exception as exc:
            self.log(
                f"🛑 Binance Demo Trading 開倉收尾失敗 {symbol}："
                f"{type(exc).__name__}: {exc}",
                "DANGER",
            )
            await self.refresh(force=True)
            return False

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
        """反轉確認後掛短效限價單；預設 GTX/Post-Only，避免確認後又追價。
        post_only=False 代表要求立即成交，改走 open_position() 市價單，不建立
        會在 15 秒後被撤銷的 GTC 限價單。

        ✅ 修正：若訊號分數達 90 分以上（強勢訊號），強制將 post_only 設為 False，
        改以市價單（open_position）立即成交進場，避免價格快速拉升時錯過行情。
        """
        # ✅ 修正：配合突破確認後限價回踩優化，90 分以上也完全恢復使用限價單，移除先前強制轉市價的設定。
        from core.config import ENTRY_SUBMISSION_ENABLED, TRADING_ENABLED, DRY_RUN, CLOSE_ONLY_MODE
        if not TRADING_ENABLED and not DRY_RUN:
            self.log(f"🛡️ [TRADING_DISABLED] 阻斷開倉: {symbol} {side} (目前為純觀測模式)", "WARNING")
            return False
        if CLOSE_ONLY_MODE:
            self.log(f"🛡️ [CLOSE_ONLY_MODE] 阻斷開倉: {symbol} {side} (只准平倉)", "WARNING")
            return False
        if not ENTRY_SUBMISSION_ENABLED:
            self.log(
                f"ENTRY_GATE {symbol} BLOCKED_ENTRY_SUBMISSION_DISABLED",
                "WARNING",
            )
            return False
        from core.config import is_entry_disabled
        if is_entry_disabled(symbol):
            return False

        entry_context = dict(entry_context or {})
        is_manual = entry_context is not None and entry_context.get("manual_entry") is True
        try:
            await asyncio.sleep(0.5)
            await self._sync_exchange_balance()
        except Exception as balance_error:
            self.log(
                f"[SKIP] 餘額同步失敗，阻止掛單 {symbol}: {type(balance_error).__name__}: {balance_error}",
                "ERROR",
            )
            return False
        entry_context["account_balance"] = float(self.get_wallet_balance())

        # DCA 分批掛單處理
        if str((entry_context or {}).get("entry_mode", "")).upper() == "CHANNEL_SWING" and not valid_entry_atr(atr):
            self.log(f"ENTRY_GATE {symbol} WAIT_INVALID_ENTRY_ATR", "WARNING")
            return False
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
            if not valid_dca_top_up:
                return False
        elif symbol in self.closing_lock or symbol in self.pending_limit_orders:
            return False

        if not post_only:
            return await self.open_position(
                symbol=symbol, side=side, price=target_price,
                amount_usdt=amount_usdt, sl=sl, tp=tp, reason=reason,
                atr=atr, leverage=leverage, signal_score=signal_score,
                entry_context=entry_ctx,
            )
        if signal_score is not None and signal_score < MIN_OPEN_SIGNAL_SCORE:
            self.log(
                f"🛑 {symbol} 訊號分數 {signal_score} 低於 {MIN_OPEN_SIGNAL_SCORE} 分下限，拒絕掛單",
                "WARNING",
            )
            return False

        current_price = float(self.tickers.get(symbol) or 0.0)
        if current_price > 0:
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
        # 見 open_position() 同一道防線的說明：amount_usdt<=0 時 qty 會是 0，
        # 直接送進 exchange.amount_to_precision() 會炸出未捕捉的交易所例外，
        # 拖垮整個主迴圈，這裡提前擋掉。
        if amount_usdt <= 0:
            
            self.log(f"🛑 {symbol} 掛單金額為 0，拒絕掛單", "WARNING")
            return False
        try:
            validate_sl_tp_pair(target_price, side, sl, tp)
        except ValueError as exc:
            self.log(f"🛑 {symbol} 進場前 SL/TP 驗證失敗：{exc}", "WARNING")
            return False
        await self._ensure_markets()
        # 現價 Post-Only 必須留在 maker 一側：多單最多掛最佳買價，空單
        # 最少掛最佳賣價。回踩目標若本來更保守，則維持原目標不追價。
        if post_only and hasattr(self.exchange, "fetch_order_book"):
            try:
                book = await self.exchange.fetch_order_book(
                    to_binance_usdm_symbol(symbol), limit=5,
                )
                if side == "LONG" and book.get("bids"):
                    target_price = min(float(target_price), float(book["bids"][0][0]))
                elif side == "SHORT" and book.get("asks"):
                    target_price = max(float(target_price), float(book["asks"][0][0]))
            except Exception:
                # 深度查詢失敗仍可依呼叫端價格送 GTX；交易所若判定會吃單，
                # 會直接拒絕而不會意外變成 taker。
                pass
        leverage = leverage or (
            get_signal_leverage(symbol, signal_score)
            if signal_score is not None
            else get_leverage(symbol)
        )
        order_side = "buy" if side == "LONG" else "sell"
        from core.services.order_sizing import calculate_order_qty
        qty = calculate_order_qty(self.exchange, symbol, amount_usdt, leverage,
                                  target_price, market_order=False)
        if qty <= 0:
            self.log(f"🛑 {symbol} 掛單數量低於交易所最小精度", "WARNING")
            return False

        # price_to_precision 純本地格式化（不會打 API），在 try 之外先算好，
        # 確保就算下面 _prepare_leverage/create_order 逾時，except 區塊裡
        # 查詢孤兒單要用的 price_str 一定已經有值，不會是未賦值狀態
        # （實測曾在 _prepare_leverage 逾時時觸發 UnboundLocalError，把
        # 整個主迴圈拖垮）。
        price_str = self._price_to_precision(symbol, target_price)
        # ──【下單前最終物理防呆鎖 (Pre-Order Guard)】──
        # 在送出市價單至交易所前的最後一刻，重新比對最新報價與當前 K 棒開盤價
        _guard_frame = entry_context.get("frame")
        if _guard_frame is None:
            _guard_frame = entry_context.get("entry_gate_frame")
        if _guard_frame is None:
            _guard_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)

        from core.services.entry_contract import entry_candle_color_problem
        _is_manual_limit = bool(
            is_manual
            or (
                isinstance(entry_context, dict)
                and (
                    entry_context.get("manual_entry") in (True, "true", "TRUE")
                    or str(entry_context.get("source") or "").upper() == "MANUAL"
                )
            )
        )
        color_problem = (
            None
            if _is_manual_limit
            else entry_candle_color_problem(_guard_frame, price, side.upper(), symbol=symbol)
        )
        if color_problem:
            self.log(f"ENTRY_CANDLE_COLOR_VETO {symbol} {side}: {color_problem}", "CRITICAL")
            return False

        try:
            await self._prepare_leverage(symbol, leverage)
            order_params = {"timeInForce": "GTX" if post_only else "GTC"}
            order = await self._send_order(
                symbol, "limit", order_side, qty, float(price_str),
                order_params, entry_context=entry_context,
            )
        except (ccxt.NetworkError, ccxt.RequestTimeout) as exc:
            # 逾時（例如幣安 -1007："執行狀態未知"）不能直接當失敗結束——
            # 單子有可能其實已經在交易所端掛成功，只是回應沒送到。若貿然
            # 回傳 False，主迴圈下一輪（5秒後）會用同一份訊號重新掛單，
            # 在交易所端疊出好幾張不受 pending_limit_orders 追蹤的孤兒
            # 限價單。掛完後主動查詢交易所目前掛單，撈到吻合的單就接手
            # 追蹤，查無此單才真的算失敗。
            order = await self._recover_order_after_timeout(symbol, order_side, price_str)
            if order is None:
                self.log(
                    f"🛑 {symbol} 限價掛單失敗（逾時且查無成交紀錄）：{type(exc).__name__}: {exc}",
                    "WARNING",
                )
                return False
            self.log(f"✅ {symbol} 限價掛單逾時但查詢確認已成功掛上，接手追蹤", "SUCCESS")
        except Exception as exc:
            self.log(
                f"🛑 {symbol} 限價掛單失敗：{type(exc).__name__}: {exc}",
                "WARNING",
            )
            return False

        self.pending_limit_orders[symbol] = {
            "order_id": order.get("id"),
            "side": side,
            "qty": qty,
            "target_price": float(price_str),
            "amount_usdt": amount_usdt,
            "sl": sl,
            "tp": tp,
            "reason": reason,
            "atr": atr,
            "leverage": leverage,
            "signal_score": signal_score,
            "placed_at": time.time(),
            "post_only": post_only,
            "entry_context": {
                key: value for key, value in entry_ctx.items()
                if key in ENTRY_CONTEXT_KEYS
            },
        }
        if self._pending_retry_streak.get(symbol, 0) == 0:
            dca_note = f" (DCA 階 {entry_ctx['dca_stage']})" if "dca_stage" in entry_ctx else ""
            self.log(
                f"📝 [短效 Maker 限價掛單] {symbol} {side} @ {price_str}（{leverage}x）{dca_note}，等待成交",
                "INFO",
            )
        return True

    async def check_pending_limit_orders(self) -> None:
        """每輪主迴圈呼叫：檢查所有限價掛單狀態，成交就補建保護單並記錄
        交易；被交易所取消/拒絕的直接清掉追蹤。超時/條件變差的主動撤單
        判斷交給 engine.py（需要策略/K線資料才能重新驗證條件），這裡只
        處理「有沒有成交」。"""
        from core.config import ENTRY_SUBMISSION_ENABLED, is_entry_disabled
        for symbol, info in list(self.pending_limit_orders.items()):
            if not ENTRY_SUBMISSION_ENABLED or is_entry_disabled(symbol):
                reason = (
                    "ENTRY_SUBMISSION_DISABLED"
                    if not ENTRY_SUBMISSION_ENABLED else "ENTRY_DISABLED_SYMBOL"
                )
                await self.cancel_pending_limit(symbol, reason)
                continue
            try:
                order_status = await self.exchange.fetch_order(info["order_id"], symbol)
            except Exception as exc:
                self.log(
                    f"⚠️ {symbol} 查詢限價單狀態失敗：{type(exc).__name__}: {exc}",
                    "WARNING",
                )
                continue

            status = order_status.get("status")
            filled_qty = float(order_status.get("filled") or 0.0)
            close_side = "sell" if info["side"] == "LONG" else "buy"

            pending_context = info.get("entry_context") or {}
            current_frame = getattr(self, "_channel_exit_frames", {}).get(symbol)
            if current_frame is None:
                current_frame = pending_context.get("entry_gate_frame")
            if current_frame is None:
                current_frame = pending_context.get("frame")
            macro_frames = getattr(self, "_macro_trend_frame_15m", {})
            current_15m = macro_frames.get(symbol) if isinstance(macro_frames, dict) else None
            if current_15m is None:
                current_15m = pending_context.get("frame_15m")
            from core.services.entry_contract import (
                automatic_entry_kc_structure_problem,
                post_close_reentry_problem,
            )
            structure_problem = automatic_entry_kc_structure_problem(
                info["side"], current_frame, pending_context, info.get("reason"),
                account=self, symbol=symbol,
            )
            post_close_problem = structure_problem or post_close_reentry_problem(
                self,
                symbol,
                info["side"],
                current_frame,
                frame_15m=current_15m,
                entry_context=pending_context,
                reason=info.get("reason"),
            )

            # Recheck the current KC direction while an entry limit is resting.
            # If the setup has turned countertrend, cancel it; if the race already
            # filled any quantity, immediately reduce-only flatten that quantity.
            try:
                if post_close_problem:
                    gate_allowed, gate_reason = False, post_close_problem
                else:
                    from core.services.math_execution_gate import validate_entry_at_execution
                    gate_allowed, gate_reason = await validate_entry_at_execution(
                        self, symbol, info["side"], info.get("entry_context"),
                    )
            except Exception as exc:
                gate_allowed, gate_reason = False, f"BLOCKED_ENTRY_MATH_RECHECK_ERROR:{type(exc).__name__}"
            if not gate_allowed:
                self.log(
                    f"PENDING_ENTRY_GATE_INVALID symbol={symbol} side={info['side']} "
                    f"reason={gate_reason} status={status} filled={filled_qty}",
                    "WARNING",
                )
                if str(status or "").lower() in {"open", "new", "partially_filled"}:
                    try:
                        await self.exchange.cancel_order(info["order_id"], symbol)
                        order_status = await self.exchange.fetch_order(info["order_id"], symbol)
                        status = order_status.get("status")
                        filled_qty = float(order_status.get("filled") or 0.0)
                    except Exception as exc:
                        # Keep tracking the order. The next poll rechecks trend and
                        # fill state, covering cancel/fill races without orphaning it.
                        self.log(
                            f"PENDING_ENTRY_CANCEL_RETRY symbol={symbol} "
                            f"order={info.get('order_id')} error={type(exc).__name__}:{exc}",
                            "WARNING",
                        )
                        continue
                if filled_qty > 0:
                    try:
                        await self._emergency_flatten(symbol, info["side"], filled_qty)
                    except Exception:
                        # Keep the order in the pending map so the next cycle retries
                        # the reduce-only flatten instead of treating it as managed.
                        continue
                    self.log(
                        f"COUNTERTREND_PENDING_FILL_FLATTENED symbol={symbol} qty={filled_qty}",
                        "DANGER",
                    )
                self.pending_limit_orders.pop(symbol, None)
                self._pending_retry_streak.pop(symbol, None)
                continue

            if status == "closed" and filled_qty > 0:
                execution_price = float(order_status.get("average") or info["target_price"])
                del self.pending_limit_orders[symbol]
                # 提前佔用孤兒保護標記：限價單成交後到 _finalize_new_position
                # 真正建好保護單這段期間，主迴圈或網頁輪詢的 update_positions()
                # 可能會搶先看到「有持倉但還沒保護單」而觸發孤兒保護機制，
                # 跟這裡疊出重複止損止盈單。先佔位讓孤兒保護機制略過這個
                # symbol，交給 _finalize_new_position 統一處理。
                self._orphan_protection_attempted.add(symbol)
                self._pending_retry_streak.pop(symbol, None)
                await self._finalize_new_position(
                    symbol, info["side"], execution_price, filled_qty,
                    info["target_price"], info["sl"], info["tp"], info["reason"],
                    info["atr"], info["leverage"], info["signal_score"], close_side,
                    info["order_id"], info["amount_usdt"],
                    entry_context=info.get("entry_context"),
                )
            elif status in ("canceled", "rejected", "expired"):
                del self.pending_limit_orders[symbol]
                if filled_qty > 0:
                    # 部分成交後被取消：剩餘數量不會再成交了，直接用已成交
                    # 的量入場，不留一個「半個部位」在系統外面沒人管。
                    execution_price = float(order_status.get("average") or info["target_price"])
                    self.log(
                        f"⚠️ {symbol} 限價單部分成交（{filled_qty}/{info['qty']}）後停止，"
                        f"以實際成交量入場",
                        "WARNING",
                    )
                    self._orphan_protection_attempted.add(symbol)
                    self._pending_retry_streak.pop(symbol, None)
                    await self._finalize_new_position(
                        symbol, info["side"], execution_price, filled_qty,
                        info["target_price"], info["sl"], info["tp"], info["reason"],
                        info["atr"], info["leverage"], info["signal_score"], close_side,
                        info["order_id"], info["amount_usdt"],
                        entry_context=info.get("entry_context"),
                    )
                else:
                    self.log(f"↩️ {symbol} 限價單已被取消/拒絕，放棄本次進場", "INFO")

    async def cancel_pending_limit(self, symbol: str, reason: str) -> None:
        """主動撤單（超時或條件變差），engine.py 呼叫。

        不設連續失敗冷卻：同一 symbol 可以無限次重新掛單，每次掛單前
        （place_limit_entry 的 MIN_OPEN_SIGNAL_SCORE 檢查）都要求分數
        重新達標，未成交/條件變差就撤單，下一輪分數夠不夠再決定要不要
        重掛，不用因為連續撤單幾次就強制冷卻一段時間錯過真正的訊號。
        """
        info = self.pending_limit_orders.get(symbol)
        if not info:
            return
        try:
            await self.exchange.cancel_order(info["order_id"], symbol)
        except Exception as exc:
            # 可能剛好在這個瞬間「完全」成交了，撤單會失敗；不主動刪追蹤
            # 記錄，讓下一輪 check_pending_limit_orders() 去確認實際狀態
            # 並收尾。
            self.log(
                f"⚠️ {symbol} 撤銷限價單失敗（可能剛好成交）：{type(exc).__name__}: {exc}",
                "WARNING",
            )
            return

        # 幣安允許取消「部分成交」單剩餘未成交的數量，這種情況 cancel_order
        # 不會丟例外，但撤單生效前那一刻可能已經有一部分數量真的成交在
        # 交易所了。撤單成功後一定要重新查一次實際成交量，不然這部分持倉
        # 會繞過 _finalize_new_position()，缺少策略算好的止損止盈距離，
        # 只能等孤兒保護機制事後用固定寬距離補一個粗糙止損（實測
        # DOT/USDT 07/28 15:03 就是這樣：策略算出來的止損距離現價只有
        # 約 0.5%，孤兒保護補的卻是 3% 開外，形同整個持倉期間沒有真正
        # 合理的風控距離，直到保本鎖第一次觸發就被正常反彈洗出場）。
        try:
            order_status = await self.exchange.fetch_order(info["order_id"], symbol)
            filled_qty = float(order_status.get("filled") or 0.0)
        except Exception:
            filled_qty = 0.0

        del self.pending_limit_orders[symbol]

        if filled_qty > 0:
            execution_price = float(order_status.get("average") or info["target_price"])
            close_side = "sell" if info["side"] == "LONG" else "buy"
            self.log(
                f"⚠️ {symbol} 撤單瞬間已部分成交（{filled_qty}/{info['qty']}），"
                f"以實際成交量入場並補上正確止損止盈",
                "WARNING",
            )
            self._orphan_protection_attempted.add(symbol)
            self._pending_retry_streak.pop(symbol, None)
            await self._finalize_new_position(
                symbol, info["side"], execution_price, filled_qty,
                info["target_price"], info["sl"], info["tp"], info["reason"],
                info["atr"], info["leverage"], info["signal_score"], close_side,
                info["order_id"], info["amount_usdt"],
                entry_context=info.get("entry_context"),
            )
            return

        streak = self._pending_retry_streak.get(symbol, 0)
        if streak == 0:
            self.log(f"↩️ [限價單撤銷] {symbol} {info['side']}：{reason}", "INFO")
        self._pending_retry_streak[symbol] = streak + 1

    async def partial_close_position(
        self,
        symbol: str,
        current_price: float,
        close_reason: str,
        fraction: float = 0.5,
        is_manual: bool = False,
    ) -> bool:
        position = self.positions.get(symbol)
        meta = self.position_meta.get(symbol, {})
        if position is not None and staged_enabled(position, meta):
            runtime = self.staged_risk_runtimes.get(symbol)
            if runtime is None or not is_manual:
                return False
            try:
                fraction = float(fraction)
            except (TypeError, ValueError, OverflowError):
                return False
            if not math.isfinite(fraction) or not 0 < fraction < 1:
                return False
            if symbol in self.closing_lock:
                return False
            self.closing_lock.add(symbol)
            try:
                return await runtime.engine.request_reduce(fraction)
            finally:
                self.closing_lock.discard(symbol)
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
        meta = self.position_meta.setdefault(symbol, {})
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
        else:
            swing_authority = None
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
        if symbol in self.pending_limit_orders:
            self.log(
                f"PARTIAL_EXIT_BLOCKED_PENDING_ENTRY symbol={symbol} "
                "reason=ENTRY_RECONCILIATION_REQUIRED",
                "WARNING",
            )
            return False
        if meta.get("channel_short_oversold_partial_order_unknown"):
            self.log(
                f"PARTIAL_EXIT_QUARANTINED symbol={symbol} "
                f"order={meta['channel_short_oversold_partial_order_unknown']}",
                "ERROR",
            )
            return False
        if meta.get("channel_short_oversold_partial_order_pending"):
            self.log(
                f"PARTIAL_EXIT_QUARANTINED symbol={symbol} "
                "reason=PERSISTED_ORDER_INTENT_REQUIRES_RECONCILIATION",
                "ERROR",
            )
            return False

        quantity = float(position.get("qty") or 0.0)
        margin = float(position.get("margin") or 0.0)
        if not math.isfinite(quantity) or quantity <= 0 or margin < 0:
            return False
        try:
            close_qty = float(self._amount_to_precision(symbol, quantity * fraction))
        except (TypeError, ValueError, OverflowError) as exc:
            self.log(
                f"PARTIAL_EXIT_INVALID_SIZE symbol={symbol}: "
                f"{type(exc).__name__}: {exc}",
                "ERROR",
            )
            return False
        if (not math.isfinite(close_qty) or close_qty <= 0
                or close_qty >= quantity):
            self.log(
                f"PARTIAL_EXIT_INVALID_SIZE symbol={symbol} "
                f"position_qty={quantity} requested_qty={close_qty}",
                "WARNING",
            )
            return False

        self.closing_lock.add(symbol)
        refresh_after_fill = False
        try:
            from core.services.exits.short_oversold_exit import (
                STATE_KEY,
                mark_partial_exit_result,
            )
            state = position.get(STATE_KEY) or meta.get(STATE_KEY) or {}
            state = dict(state)
            state["partial_exit_pending"] = True
            position[STATE_KEY] = dict(state)
            meta[STATE_KEY] = dict(state)
            meta["channel_short_oversold_partial_order_pending"] = {
                "qty": close_qty,
                "reason": close_reason,
                "started_at": time.time(),
            }
            self.save_state()

            try:
                managed = _is_trend_lock_managed(position, meta)
                if managed:
                    cleanup_ok = await self._cancel_trend_lock_native_profit_exits(
                        {symbol},
                    )
                    if not cleanup_ok:
                        raise RuntimeError(
                            "managed native TP/trailing cleanup is unverified"
                        )
                else:
                    await self._cancel_all_orders(symbol)
            except Exception as exc:
                meta.pop("channel_short_oversold_partial_order_pending", None)
                mark_partial_exit_result(position, meta, completed=False)
                self.save_state()
                self.log(
                    f"PARTIAL_EXIT_CANCEL_FAILED symbol={symbol}: "
                    f"{type(exc).__name__}: {exc}",
                    "ERROR",
                )
                return False

            from core.gates.trend_riding_strategy import AntiSlippageOrderExecutor
            try:
                filled_ok, order = (
                    await AntiSlippageOrderExecutor.execute_confirmed_limit_close(
                        account=self,
                        symbol=symbol,
                        side=position["side"],
                        qty=close_qty,
                        live_price=current_price,
                        offset_pct=0.002,
                        watchdog_timeout_sec=3.0,
                    )
                )
            except Exception as exc:
                order = {"error": "SUBMISSION_OR_STATUS_UNKNOWN"}
                self.log(
                    f"PARTIAL_EXIT_SUBMISSION_UNKNOWN symbol={symbol}: "
                    f"{type(exc).__name__}: {exc}",
                    "ERROR",
                )
                meta["channel_short_oversold_partial_order_unknown"] = "UNKNOWN"
                meta.pop("channel_short_oversold_partial_order_pending", None)
                mark_partial_exit_result(
                    position, meta, completed=False, quarantined=True,
                )
                self.save_state()
                return False

            filled = float(order.get("filled") or 0.0)
            if not filled_ok and filled <= 0:
                error = str(order.get("error") or "UNKNOWN")
                if error in {
                    "ORDER_STATUS_UNKNOWN",
                    "CANCEL_STATUS_UNKNOWN",
                    "CANCEL_NOT_CONFIRMED",
                    "NO_ORDER_ID",
                }:
                    meta["channel_short_oversold_partial_order_unknown"] = (
                        str(order.get("id") or "UNKNOWN")
                    )
                    mark_partial_exit_result(
                        position, meta, completed=False, quarantined=True,
                    )
                else:
                    meta.pop("channel_short_oversold_partial_order_pending", None)
                    mark_partial_exit_result(position, meta, completed=False)
                self.save_state()
                self.log(
                    f"PARTIAL_EXIT_UNFILLED symbol={symbol} error={error}",
                    "WARNING",
                )
                return False

            if not math.isfinite(filled) or filled <= 0 or filled > quantity:
                meta["channel_short_oversold_partial_order_unknown"] = (
                    str(order.get("id") or "UNKNOWN")
                )
                mark_partial_exit_result(
                    position, meta, completed=False, quarantined=True,
                )
                self.save_state()
                self.log(
                    f"PARTIAL_EXIT_INVALID_FILL symbol={symbol} filled={filled}",
                    "ERROR",
                )
                return False

            execution_price = float(order.get("average") or current_price)
            if not math.isfinite(execution_price) or execution_price <= 0:
                meta["channel_short_oversold_partial_order_unknown"] = (
                    str(order.get("id") or "UNKNOWN")
                )
                mark_partial_exit_result(
                    position, meta, completed=False, quarantined=True,
                )
                self.save_state()
                self.log(
                    f"PARTIAL_EXIT_INVALID_AVERAGE symbol={symbol} "
                    f"average={execution_price}",
                    "ERROR",
                )
                return False

            side = str(position["side"]).upper()
            entry_price = float(position["entry_price"])
            closed_margin = margin * (filled / quantity)
            raw_pnl = (
                (execution_price - entry_price) * filled
                if side == "LONG"
                else (entry_price - execution_price) * filled
            )
            open_fee = entry_price * filled * TAKER_FEE_RATE
            close_fee = execution_price * filled * TAKER_FEE_RATE
            net_pnl = raw_pnl - open_fee - close_fee
            position["qty"] = quantity - filled
            position["margin"] = max(0.0, margin - closed_margin)
            position["is_half_closed"] = True
            meta["is_half_closed"] = True
            meta.pop("channel_short_oversold_partial_order_pending", None)
            meta.pop("channel_short_oversold_partial_order_unknown", None)
            meta["channel_short_oversold_partial_close_done"] = True
            position["unrealized_pnl"] = (
                (current_price - entry_price) * position["qty"]
                * (1 if side == "LONG" else -1)
            )
            mark_partial_exit_result(position, meta, completed=True)
            self.realized_pnl += net_pnl

            from core.services.post_profit_lock_gate import profit_exit_fields
            trade_ms = int(time.time() * 1000)
            closed_position = dict(position)
            closed_position["qty"] = filled
            self.trades.insert(0, {
                "id": trade_ms,
                **profit_exit_fields(
                    closed_position, close_reason, trade_ms, net_pnl=net_pnl,
                ),
                "time": get_taipei_now_str("%m/%d %H:%M:%S"),
                "symbol": symbol,
                "action": f"PARTIAL_CLOSE_{side}",
                "side": side,
                "price": execution_price,
                "qty": filled,
                "amount": closed_margin,
                "fee": round(open_fee + close_fee, 4),
                "pnl": round(net_pnl, 4),
                "status": "PARTIAL_CLOSED",
                "reason": close_reason,
                "exchange_order_id": order.get("id"),
                **{key: position.get(key) for key in ENTRY_CONTEXT_KEYS},
            })
            self.save_state()
            refresh_after_fill = True
            self.log(
                f"PARTIAL_CLOSE symbol={symbol} side={side} qty={filled:.8g} "
                f"remaining={position['qty']:.8g} price={execution_price:.8g} "
                f"net_pnl={net_pnl:+.4f} reason={close_reason}",
                "SUCCESS" if net_pnl >= 0 else "WARNING",
            )
        finally:
            self.closing_lock.discard(symbol)

        if refresh_after_fill:
            try:
                await self.refresh(force=True)
            except Exception as exc:
                self.log(
                    f"PARTIAL_CLOSE_SYNC_PENDING symbol={symbol}: "
                    f"{type(exc).__name__}: {exc}",
                    "WARNING",
                )
        return refresh_after_fill

    async def close_position(
        self, symbol: str, current_price: float, close_reason: str, is_manual: bool = False, is_limit: bool = False, limit_price: float = None
    ) -> bool:
        from core.config import TRADING_ENABLED, DRY_RUN
        if not TRADING_ENABLED and not DRY_RUN:
            self.log(f"🛡️ [TRADING_DISABLED] 阻斷平倉: {symbol} reason={close_reason} (目前為純觀測模式)", "WARNING")
            return False
        if symbol not in self.positions or symbol in self.closing_lock:
            return False
        position = self.positions[symbol]
        meta = self.position_meta.get(symbol, {})
        from core.services.lobster_5m_policy import lobster_midline_exit_reason
        lobster_midline_candidate = lobster_midline_exit_reason(
            symbol, close_reason,
        )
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
            loss_pct = adverse_price_loss_pct(position, current_price)
            self.log(
                f"ENTRY_CANDLE_EXIT_LOCK symbol={symbol} side={position.get('side')} "
                f"reason={close_reason} loss_pct={loss_pct if loss_pct is not None else 'UNKNOWN'}",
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
        if staged_enabled(position, meta) and is_manual and not is_limit:
            runtime = self.staged_risk_runtimes.get(symbol)
            if runtime is None:
                return False
            self.closing_lock.add(symbol)
            try:
                closed = await runtime.engine.request_close(close_reason)
            finally:
                self.closing_lock.discard(symbol)
            if closed:
                await self.refresh(force=True)
            return closed
        from core.services.math_execution_gate import (
            is_emergency_exit, validate_exit_at_execution,
        )
        from core.gates.true_pivot_gate import is_urgent_safety_exit_reason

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
        emergency_exit = is_emergency_exit(close_reason)
        urgent_safety_exit = is_urgent_safety_exit_reason(close_reason)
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
        lobster_authorized_exit = bool(lobster_midline_candidate and close_problem is None)
        if lobster_authorized_exit:
            urgent_safety_exit = True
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
        if math_reason == "PROFIT_CONFIRMED_TRUE_PIVOT_APPROVED":
            from core.services.exits.strict_true_pivot import persist_profit_pivot_exit

            persist_profit_pivot_exit(
                self, symbol, position, close_reason, math_details, strict_save=True,
            )
        is_wild_swing = str(
            position.get("entry_mode") or meta.get("entry_mode") or ""
        ).upper() == "WILD_SWING"
        if is_wild_swing and meta.get("wild_swing_close_unknown"):
            pending_id = str(meta["wild_swing_close_unknown"])
            try:
                pending_order = await self.exchange.fetch_order(pending_id, symbol)
                pending_status = str(pending_order.get("status") or "").lower()
                if pending_status in ("open", "new", "partially_filled"):
                    await self._cancel_order(symbol, pending_id)
                    pending_order = await self.exchange.fetch_order(pending_id, symbol)
                    pending_status = str(pending_order.get("status") or "").lower()
            except Exception as exc:
                self.log(
                    f"🚨 {symbol} 平倉委託 {pending_id} 仍無法核實，禁止重送："
                    f"{type(exc).__name__}: {exc}",
                    "ERROR",
                )
                return False
            pending_filled = float(pending_order.get("filled") or 0.0)
            if pending_status not in (
                "canceled", "cancelled", "expired", "rejected", "closed", "filled",
            ) or pending_filled > 0:
                self.log(
                    f"🚨 {symbol} 舊平倉委託狀態={pending_status}, 成交量={pending_filled}; "
                    "需人工/帳戶對帳後才能繼續",
                    "ERROR",
                )
                return False
            meta.pop("wild_swing_close_unknown", None)
            self.save_state()
        if is_wild_swing and meta.get("wild_swing_close_unknown"):
            self.log(
                f"🚨 {symbol} 有未核實的策略平倉委託 "
                f"{meta['wild_swing_close_unknown']}，完成帳戶對帳前禁止重送",
                "ERROR",
            )
            return False

        # ──【平倉警報與根因溯源打印 (Root Cause Logging)】──
        import inspect
        caller_frame = inspect.currentframe().f_back
        caller_file = caller_frame.f_code.co_filename.split('/')[-1] if caller_frame else 'UNKNOWN'
        caller_func = caller_frame.f_code.co_name if caller_frame else 'UNKNOWN'
        caller_line = caller_frame.f_lineno if caller_frame else 0
        trigger_source = f"{caller_file}:{caller_line}"

        # 獲取 5M 已確認收盤 K 棒指標
        frame_5m = getattr(getattr(self, 'engine', None), '_channel_exit_frames', {}).get(symbol)
        ma15_5m = 0.0
        c_5m_closed = 0.0
        if frame_5m is not None and len(frame_5m) >= 2:
            if 'is_closed' in frame_5m.columns:
                closed_bars = frame_5m[frame_5m['is_closed'] == True]
                last_closed = closed_bars.iloc[-1] if len(closed_bars) >= 1 else frame_5m.iloc[-2]
            else:
                last_closed = frame_5m.iloc[-2] if len(frame_5m) >= 3 else frame_5m.iloc[-1]
            ma15_5m = float(last_closed.get('ma15', 0.0))
            c_5m_closed = float(last_closed.get('close', 0.0))

        log_alarm = (f"[平倉警報] 觸發來源檔案: {trigger_source} | 函數: {caller_func} | "
                     f"理由: {close_reason} | 當前價格: {current_price} | 5M_MA15: {ma15_5m} | 5M_Close: {c_5m_closed}")
        self.log(log_alarm, 'WARNING')
        print(log_alarm, flush=True)

        # Mathematical exit authorization replaces the retired 5m MA wall.
        priority_exit = str(close_reason or "").upper().startswith("PRIORITY_EXIT_")
        if staged_enabled(position, meta) and not priority_exit:
            runtime = self.staged_risk_runtimes.get(symbol)
            if runtime is None or not is_manual or is_limit:
                return False
            self.closing_lock.add(symbol)
            try:
                closed = await runtime.engine.request_close(close_reason)
            finally:
                self.closing_lock.discard(symbol)
            if closed:
                await self.refresh(force=True)
            return closed
        pv_exit_approved = (math_reason == "PEAK_VALLEY_LOW_LATENCY_EXIT_APPROVED")
        # 若全域關閉自動停損，非手動呼叫一律拒絕自動平倉
        if (DISABLE_STOP_LOSS and not is_manual and not emergency_exit
                and not lobster_authorized_exit
                and math_reason != "PROFIT_CONFIRMED_TRUE_PIVOT_APPROVED"
                and not pv_exit_approved):
            reject_key = (symbol, close_reason)
            now_ts = time.time()
            if now_ts - self._auto_close_reject_logged_at.get(reject_key, 0.0) >= 30.0:
                self._auto_close_reject_logged_at[reject_key] = now_ts
                self.log(f"⏸️ [自動停損已停用] 拒絕自動平倉 {symbol} ({close_reason})", "INFO")
            return False
        if (not is_manual and ONLY_CLOSE_ON_PROFIT and not emergency_exit
                and not lobster_authorized_exit
                and math_reason != "PROFIT_CONFIRMED_TRUE_PIVOT_APPROVED"
                and not pv_exit_approved):
            position = self.positions[symbol]
            side = position["side"]
            entry_price = position["entry_price"]
            qty = position["qty"]
            exec_close_price = current_price * (1 - SLIPPAGE_PCT) if side == "LONG" else current_price * (1 + SLIPPAGE_PCT)
            raw_pnl = (
                (exec_close_price - entry_price) * qty if side == "LONG"
                else (entry_price - exec_close_price) * qty
            )
            open_fee = entry_price * qty * TAKER_FEE_RATE
            close_fee = exec_close_price * qty * TAKER_FEE_RATE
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
        # Urgent safety and priority exits bypass the ordinary close retry delay.
        _now = time.time()
        urgent_close = urgent_safety_exit or priority_exit
        strategy_close = str(close_reason).strip() != "手動平倉"
        _retry_after = getattr(self, "_close_retry_after", {}).get(symbol, 0.0)
        if not urgent_close and (not is_manual or strategy_close) and _now < _retry_after:
            return False
        self.closing_lock.add(symbol)
        self.last_closed_at[symbol] = _now
        position = dict(self.positions[symbol])
        self.last_closed_side[symbol] = position.get("side", "")
        self.last_closed_price[symbol] = float(position.get("entry_price", 0.0))
        try:
            # Urgent safety exits must not wait for ordinary order cleanup or limit fills.
            close_side = "sell" if position["side"] == "LONG" else "buy"
            if not (urgent_safety_exit or priority_exit):
                if _is_trend_lock_managed(position, meta):
                    cleanup_ok = await self._cancel_trend_lock_native_profit_exits(
                        {symbol},
                    )
                    if not cleanup_ok:
                        raise RuntimeError(
                            "managed native TP/trailing cleanup is unverified"
                        )
                else:
                    await self._cancel_all_orders(symbol)

            is_ratchet_lock = "RATCHET_PROFIT_LOCK" in str(close_reason) or (is_limit and limit_price is not None)
            if urgent_safety_exit:
                self.log(
                    f"🚨 [URGENT_MARKET_CLOSE] {symbol} {close_side} "
                    f"使用 reduceOnly 市價平倉 ({close_reason})",
                    "DANGER",
                )
                order = await self._send_order(
                    symbol,
                    "market",
                    close_side,
                    float(position["qty"]),
                    None,
                    {"reduceOnly": True, "newOrderRespType": "RESULT"},
                )
                order_status = str((order or {}).get("status") or "").lower()
                order_id = (order or {}).get("id") or (order or {}).get("orderId")
                if order_id and order_status not in ("closed", "filled"):
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        fetched = await self.exchange.fetch_order(str(order_id), symbol)
                        if isinstance(fetched, dict):
                            order = fetched
                            order_status = str(order.get("status") or "").lower()
                            if order_status in (
                                "closed", "filled", "canceled", "cancelled",
                                "expired", "rejected",
                            ):
                                break
                        await asyncio.sleep(0.15)
            elif is_wild_swing:
                from core.gates.trend_riding_strategy import AntiSlippageOrderExecutor
                completed, order = await AntiSlippageOrderExecutor.execute_confirmed_limit_close(
                    account=self,
                    symbol=symbol,
                    side=position["side"],
                    qty=float(position["qty"]),
                    live_price=float(current_price),
                    offset_pct=0.0025,
                    watchdog_timeout_sec=3.0,
                    initial_limit_price=limit_price,
                )
                if not completed:
                    raise RuntimeError(
                        f"Wild Swing limit close not fully confirmed: {order.get('error', 'UNKNOWN')}"
                    )
            elif is_ratchet_lock and limit_price:
                from core.gates.trend_riding_strategy import AntiSlippageOrderExecutor
                order_price = float(self._price_to_precision(symbol, limit_price))
                completed, order = (
                    await AntiSlippageOrderExecutor.execute_confirmed_limit_close(
                        account=self,
                        symbol=symbol,
                        side=position["side"],
                        qty=float(position["qty"]),
                        live_price=float(current_price),
                        initial_limit_price=order_price,
                    )
                )
                if not completed:
                    raise RuntimeError(
                        f"Ratchet close fill not confirmed: "
                        f"{order.get('error', 'UNKNOWN')}"
                    )
            elif pv_exit_approved and not is_limit:
                # 峰谷低延遲與條件式反手平倉：先直接送出 reduceOnly 市價平倉單，確認完全成交歸零後才允許反手開倉
                self.log(
                    f"⚡ [PV_MARKET_CLOSE] {symbol} {close_side} 送出低延遲市價平倉單 ({close_reason})",
                    "INFO",
                )
                order = await self._send_order(
                    symbol,
                    "market",
                    close_side,
                    float(position["qty"]),
                    None,
                    {"reduceOnly": True, "newOrderRespType": "RESULT"},
                )
                order_status = str((order or {}).get("status") or "").lower()
                order_id = (order or {}).get("id") or (order or {}).get("orderId")
                if order_id and order_status not in ("closed", "filled"):
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        fetched = await self.exchange.fetch_order(str(order_id), symbol)
                        if isinstance(fetched, dict):
                            order = fetched
                            st = str(order.get("status") or "").lower()
                            if st in ("closed", "filled", "canceled", "cancelled", "expired", "rejected"):
                                break
                        await asyncio.sleep(0.15)
            else:
                from core.gates.trend_riding_strategy import AntiSlippageOrderExecutor
                self.log(
                    f"🛡️ [限價防滑平倉] {symbol} {close_side} "
                    "使用單一確認執行器，等待實際成交",
                    "INFO",
                )
                completed, order = (
                    await AntiSlippageOrderExecutor.execute_confirmed_limit_close(
                        account=self,
                        symbol=symbol,
                        side=position["side"],
                        qty=float(position["qty"]),
                        live_price=float(current_price),
                        offset_pct=0.002,
                    )
                )
                if not completed:
                    raise RuntimeError(
                        f"Position close fill not confirmed: "
                        f"{order.get('error', 'UNKNOWN')}"
                    )
            from core.services.post_profit_lock_gate import profit_exit_fields, confirmed_full_close
            profit_candidate = profit_exit_fields(position, close_reason, time.time()*1000)
            from core.services.impulse_breakout import reverse_close_fields
            reverse_candidate = reverse_close_fields(position, close_reason, time.time()*1000)
            if not confirmed_full_close(order, position['qty']):
                # Keep the position and pending close until authoritative fill evidence.
                raise ValueError('Strategy exit not confirmed fully filled; no close receipt recorded')
            # 成交已確認後才清除剩餘委託；未成交／狀態未知時保留原生硬止損。
            await self._cancel_all_orders(symbol)
            execution_price = float(order.get("average") or current_price)
            # ✅ B. 滑點稽核：計算實際成交滑點，超出門檻即記錄 WARNING
            if CLOSE_SLIPPAGE_WARN_PCT > 0 and current_price > 0:
                side_sign = 1 if position["side"] == "LONG" else -1
                actual_slippage = side_sign * (current_price - execution_price) / current_price
                if actual_slippage > CLOSE_SLIPPAGE_WARN_PCT:
                    self.log(
                        f"⚠️ [滑點警告] {symbol} {position['side']} 平倉滑點 {actual_slippage:.4%} "
                        f"超出門檻 {CLOSE_SLIPPAGE_WARN_PCT:.4%} "
                        f"（觸發價: {current_price:.6g} → 成交均價: {execution_price:.6g}，原因: {close_reason}）",
                        "WARNING",
                    )
            raw_pnl = (
                (execution_price - position["entry_price"]) * position["qty"]
                if position["side"] == "LONG"
                else (position["entry_price"] - execution_price) * position["qty"]
            )
            open_fee = position["entry_price"] * position["qty"] * TAKER_FEE_RATE
            close_fee = execution_price * position["qty"] * TAKER_FEE_RATE
            total_fee = open_fee + close_fee
            net_pnl = raw_pnl - total_fee
            self.realized_pnl += net_pnl
            self.last_closed_price[symbol] = float(execution_price)
            if not hasattr(self, "last_closed_trades"):
                self.last_closed_trades = {}
            self.last_closed_trades[symbol] = {
                "side": str(position["side"]).lower(),
                "price": float(execution_price),
                "bar_index": int(time.time() * 1000 // 60_000),
                "time": time.time(),
                "timestamp_ms": int(time.time() * 1000),
                "reason": str(close_reason),
            }
            from core.services.post_profit_lock_gate import profit_exit_fields
            profit_exit_ms = int(time.time() * 1000)
            profit_fields = profit_exit_fields(position, close_reason, profit_exit_ms, net_pnl=net_pnl)
            from core.services.impulse_breakout import reverse_close_fields
            profit_fields.update(reverse_close_fields(position, close_reason, profit_exit_ms))
            self.trades.insert(0, {
                "id": profit_exit_ms,
                **profit_fields,
                "time": get_taipei_now_str("%m/%d %H:%M:%S"),
                "symbol": symbol,
                "action": f"CLOSE_{position['side']}",
                "side": position["side"],
                "price": execution_price,
                "qty": position["qty"],
                "amount": position.get("margin", 0.0),
                "fee": round(total_fee, 4),
                "pnl": round(net_pnl, 4),
                "status": "CLOSED",
                "reason": close_reason,
                "exchange_order_id": order.get("id"),
                **{key: position.get(key) for key in ENTRY_CONTEXT_KEYS},
            })
            from core.services.post_exit_reentry_guard import (
                record_post_exit_1m_lock,
            )
            record_post_exit_1m_lock(
                self, symbol, position["side"], close_reason, profit_exit_ms,
            )
            self.position_meta.pop(symbol, None)
            self.positions.pop(symbol, None)
            self.pending_limit_orders.pop(symbol, None)
            from core.gates.master_gate_funnel import record_position_close
            record_position_close(symbol, position["side"], close_reason)
            generations = getattr(self, "_close_generation", None)
            if generations is None:
                generations = self._close_generation = {}
            generations[symbol] = generations.get(symbol, 0) + 1
            self._close_retry_after.pop(symbol, None)
            self.save_state()
            try:
                await asyncio.sleep(0.5)
                await self.refresh(force=True)
            except Exception as refresh_error:
                self.log(f"⚠️ {symbol} 已成交平倉，帳戶同步稍後重試：{refresh_error}", "WARNING")
            self.log(
                f"🏁 Binance Demo Trading 平倉 [{position['side']}] {symbol} @ "
                f"{execution_price:.6f} | 淨損益: {net_pnl:+.2f} USDT ({close_reason})",
                "SUCCESS" if net_pnl >= 0 else "DANGER",
            )
            if self.on_trade_closed:
                try:
                    self.on_trade_closed()
                except Exception:
                    pass
            return True
        except Exception as exc:
            # Keep urgent exit failures on a short retry interval without clearing the position.
            cooldown_secs = (
                3.0 if is_wild_swing
                else 5.0 if urgent_safety_exit or str(close_reason).startswith("REVERSE_ON_")
                else 30.0
            )
            self._close_retry_after[symbol] = time.time() + cooldown_secs
            self.log(
                f"🚨 Binance Demo Trading 平倉失敗 {symbol}（{cooldown_secs:g} 秒後自動重試）："
                f"{type(exc).__name__}: {exc}",
                "DANGER",
            )
            return False
        finally:
            self.closing_lock.discard(symbol)



    async def clear_channel_profit_lock(self, symbol: str) -> bool:
        if symbol not in self.positions or symbol in self.closing_lock:
            return False
        pos = self.positions[symbol]
        meta = self.position_meta.setdefault(symbol, {})
        if not meta.get("channel_cross_lock"):
            return False
        order_id = meta.get("channel_lock_algo_id")
        restored = float(meta.get("channel_pre_lock_sl") or pos.get("initial_sl") or meta.get("initial_sl") or 0.0)
        try:
            # Restore the original protection before removing the temporary lock.
            if order_id and restored > 0 and not meta.get("channel_restored_stop_id"):
                order = await self._create_protection_order(
                    symbol, "sell" if pos["side"] == "LONG" else "buy",
                    "STOP_MARKET", pos["qty"], restored,
                )
                meta["channel_restored_stop_id"] = order.get("algoId") or order.get("id")
                self.save_state()
            if order_id:
                await self.exchange.request("algoOrder", "fapiPrivate", "DELETE", {"algoId": order_id})
        except Exception as exc:
            self.log(f"⚠️ {symbol} 解除鎖損益失敗，保留 SL 待重試：{exc}", "WARNING")
            return False
        for source in (pos, meta):
            source["sl"] = restored
            source["is_breakeven_moved"] = False
            for key in ("channel_cross_lock", "channel_pre_lock_sl", "channel_lock_algo_id", "channel_restored_stop_id"):
                source.pop(key, None)
        self.save_state()
        return True

    async def trail_stop_loss(
        self, symbol: str, new_sl_price: float, mark_profit_locked: bool = True
    ) -> bool:
        """移動市價止損：取消舊止損單，在新位置重新掛保護單。
        止損線只往有利方向移動，呼叫端負責確認 new_sl_price 已經比 current_sl 更好。
        mark_profit_locked 預設True（真正的移動停利，止損已經鎖到保本以上）；
        軟性警訊收緊止損只是把止損往進場價方向拉近、不保證已經是正的，
        呼叫時要傳 mark_profit_locked=False，避免誤標記 is_breakeven_moved
        （會讓平倉原因誤顯示「移動止利」，還會讓5m出場防線誤判成「已經
        保護過」而提早放行）。"""
        if symbol not in self.positions or symbol in self.closing_lock:
            return False
        position = self.positions[symbol]
        from core.services.math_execution_gate import is_entry_bar
        frame_provider = getattr(self, "channel_exit_frame_provider", None)
        entry_frame = frame_provider(symbol) if callable(frame_provider) else None
        if is_entry_bar(position, entry_frame):
            self.log(f"🛡️ {symbol} 開倉當根禁止收緊止損線", "WARNING")
            return False
        meta = self.position_meta.get(symbol, {})
        if position.get("no_rigid_sl") or meta.get("no_rigid_sl"):
            self.log(f"🛡️ {symbol} 方案 B 無硬止損模式：禁止修改或移動止損線！", "INFO")
            return False
        current_sl = float(position.get("sl") or meta.get("sl") or 0.0)
        if not math.isfinite(new_sl_price) or new_sl_price <= 0:
            return False
        if current_sl > 0 and ((position["side"] == "LONG" and new_sl_price <= current_sl)
                               or (position["side"] == "SHORT" and new_sl_price >= current_sl)):
            return False
        tp_price = float(meta.get("tp") or position.get("tp") or 0.0)
        entry_price = float(position.get("entry_price") or meta.get("entry_price") or 0.0)
        if tp_price > 0 and entry_price > 0:
            try:
                validate_sl_tp_pair(
                    entry_price, position["side"], new_sl_price, tp_price,
                    allow_profit_lock=True,
                )
            except ValueError:
                self.log(
                    f"🛑 {symbol} 移動止損更新失敗：SL/TP 方向或風報比不合法，忽略更新（SL={new_sl_price}，TP={tp_price}）",
                    "WARNING",
                )
                return False
        close_side = "sell" if position["side"] == "LONG" else "buy"
        qty = position["qty"]
        try:
            new_sl_price = float(self._price_to_precision(symbol, new_sl_price))

            # 取消所有現有保護單
            await self._cancel_all_orders(symbol)
            # 重新掛新止損單
            stop_order = await self._create_protection_order(
                symbol, close_side, "STOP_MARKET", qty, new_sl_price,
            )
            meta["channel_lock_algo_id"] = stop_order.get("algoId") or stop_order.get("id")
            # 如果止利仍啟用，同步重建止利單
            if tp_price > 0 and not DISABLE_TAKE_PROFIT:
                await self._create_protection_order(
                    symbol, close_side, "TAKE_PROFIT_MARKET", qty, tp_price
                )
            # 更新本地 meta 和 position 的 sl 紀錄
            meta["sl"] = new_sl_price
            if mark_profit_locked:
                meta["is_breakeven_moved"] = True
                position["is_breakeven_moved"] = True
            self.position_meta[symbol] = meta
            position["sl"] = new_sl_price
            self.positions[symbol] = position
            self.save_state()
            self.log(
                f"🔼 [移動止損] {symbol} 止損線移至 {new_sl_price:.6g}",
                "INFO",
            )
            return True
        except Exception as exc:
            self.log(
                f"⚠️ [移動止損] {symbol} 更新止損單失敗：{type(exc).__name__}: {exc}",
                "WARNING",
            )
            return False
