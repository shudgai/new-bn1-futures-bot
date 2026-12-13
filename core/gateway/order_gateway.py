"""Unified Order Gateway (Last-Mile Dispatcher) with Strict Kill-Switch Enforcement."""

from __future__ import annotations
import asyncio
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from core.config import is_live_trading_allowed, CLOSE_ONLY_MODE, DRY_RUN, TRADING_ENABLED
from core.models.trading_types import (
    IntentType, PositionSnapshot, Side, TradeIntent, PositionStateMachine, PositionStatus,
)
from core.symbol_aliases import to_binance_usdm_symbol

logger = logging.getLogger("uvicorn.error")


def _reconciled_stop_close_reason(position, realized_pnl: float) -> str:
    """Distinguish a profitable trailing/lock stop from an adverse hard stop."""
    try:
        entry = float(position.entry_price)
        stop = float(position.stop_loss_price or 0.0)
        side = position.side
        is_profit_stop = (
            realized_pnl > 0 and entry > 0 and stop > 0
            and ((side == Side.LONG and stop >= entry)
                 or (side == Side.SHORT and stop <= entry))
        )
        return "PROFIT_LOCK_STOP" if is_profit_stop else "STOP_LOSS"
    except (AttributeError, TypeError, ValueError, OverflowError):
        return "STOP_LOSS"


@dataclass
class OrderResult:
    """Standardized result returned by the Order Gateway."""
    success: bool
    order_id: str
    symbol: str
    side: str
    order_type: str
    qty: float
    price: float = 0.0
    status: str = "PENDING"
    is_dry_run: bool = False
    message: str = ""
    timestamp_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    raw_response: Dict[str, Any] = field(default_factory=dict)
    requested_qty: float = 0.0
    filled_qty: float = 0.0


class OrderGateway:
    """Single, unified gateway through which all order creation, cancellation, and margin settings pass."""

    def __init__(
        self,
        exchange: Any = None,
        max_order_usdt: Optional[float] = None,
        slippage_tolerance_pct: float = 0.005,
        default_leverage: int = 5,
        default_margin_type: str = "ISOLATED",
    ):
        self.exchange = exchange
        self.max_order_usdt = float(
            max_order_usdt
            if max_order_usdt is not None
            else os.getenv("MAX_ORDER_USDT", "10000.0")
        )
        self.slippage_tolerance_pct = slippage_tolerance_pct
        self.default_leverage = default_leverage
        self.default_margin_type = default_margin_type
        self._symbol_margins: Dict[str, Dict[str, Any]] = {}
        self._active_stop_losses: Dict[str, str] = {}
        self._execution_lock = asyncio.Lock()

    async def setup_symbol_margin(
        self,
        symbol: str,
        leverage: int = 5,
        margin_type: str = "ISOLATED",
    ) -> bool:
        """Configure isolated margin mode and leverage cap for the symbol."""
        if not is_live_trading_allowed():
            self._symbol_margins[symbol] = {
                "leverage": leverage,
                "margin_type": margin_type,
                "is_dry_run": True,
            }
            logger.info(
                "🛡️ [ORDER_GATEWAY_DRY_RUN] 模擬設定保證金: symbol=%s leverage=%dx margin_type=%s",
                symbol, leverage, margin_type,
            )
            return True

        if not self.exchange:
            logger.error("GATEWAY_ERROR: 未配置交易所實例，無法設定槓桿與逐倉模式")
            return False

        try:
            market_sym = to_binance_usdm_symbol(symbol)
            # 1. 設定逐倉模式 (ISOLATED)
            if hasattr(self.exchange, "set_margin_type"):
                try:
                    await self.exchange.set_margin_type(margin_type, market_sym)
                except Exception as exc:
                    # Binance throws error if margin type is already isolated
                    if "No need to change" not in str(exc) and "margin type" not in str(exc).lower():
                        logger.warning("GATEWAY_MARGIN_TYPE_WARN symbol=%s error=%s", symbol, exc)

            # 2. 設定槓桿倍數 (Leverage)
            if hasattr(self.exchange, "set_leverage"):
                await self.exchange.set_leverage(leverage, market_sym)

            self._symbol_margins[symbol] = {
                "leverage": leverage,
                "margin_type": margin_type,
                "is_dry_run": False,
            }
            logger.info("✅ GATEWAY_MARGIN_SETUP symbol=%s leverage=%dx margin_type=%s", symbol, leverage, margin_type)
            return True
        except Exception as exc:
            logger.error("❌ GATEWAY_MARGIN_SETUP_FAILED symbol=%s error=%s", symbol, exc)
            return False

    def get_active_stop_loss(self, symbol: str) -> Optional[str]:
        """Return the active STOP_MARKET order ID for the symbol if present."""
        return self._active_stop_losses.get(symbol)

    async def cancel_active_stop_loss(self, symbol: str) -> bool:
        """Cancel and untrack any existing STOP_MARKET order for the symbol."""
        sl_order_id = self._active_stop_losses.pop(symbol, None)
        if not sl_order_id:
            return False
        if not is_live_trading_allowed():
            logger.info(
                "🔭 [ORDER_GATEWAY_DRY_RUN] 取消/清理 STOP_MARKET 止損單: symbol=%s order_id=%s",
                symbol, sl_order_id,
            )
            return True
        return await self.cancel_order(symbol, sl_order_id)

    async def fetch_position(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch real-time position from exchange if supported."""
        if not is_live_trading_allowed() or not self.exchange:
            return None
        try:
            market_sym = to_binance_usdm_symbol(symbol)
            if hasattr(self.exchange, "fetch_positions"):
                positions = await self.exchange.fetch_positions([market_sym])
                for p in positions:
                    sym = p.get("symbol") or p.get("info", {}).get("symbol")
                    if sym in (symbol, market_sym):
                        contracts = float(p.get("contracts") or p.get("amount") or 0.0)
                        if contracts > 0:
                            return p
            elif hasattr(self.exchange, "fetch_position"):
                return await self.exchange.fetch_position(market_sym)
        except Exception as exc:
            logger.error("GATEWAY_FETCH_POSITION_ERROR symbol=%s error=%s", symbol, exc)
        return None

    async def fetch_order(self, order_id: str, symbol: str) -> Optional[Dict[str, Any]]:
        """Safely fetch single order status without crashing caller."""
        if not is_live_trading_allowed() or not self.exchange:
            return None
        try:
            market_sym = to_binance_usdm_symbol(symbol)
            if hasattr(self.exchange, "fetch_order"):
                return await self.exchange.fetch_order(order_id, market_sym)
        except Exception as exc:
            logger.warning("GATEWAY_FETCH_ORDER_WARN symbol=%s order_id=%s error=%s", symbol, order_id, exc)
        return None

    async def verify_position_flat(self, symbol: str) -> Optional[bool]:
        """Return True only when a successful exchange query confirms no position."""
        if not is_live_trading_allowed() or not self.exchange:
            return None
        if not hasattr(self.exchange, "fetch_positions"):
            return None
        try:
            market_sym = to_binance_usdm_symbol(symbol)
            positions = await self.exchange.fetch_positions([market_sym])
            if not isinstance(positions, list):
                return None
            expected_symbols = {
                str(symbol).upper(),
                str(market_sym).upper(),
                str(market_sym).split(":")[0].upper(),
                str(market_sym).replace("/", "").replace(":USDT", "").upper(),
            }
            for position in positions:
                if not isinstance(position, dict):
                    return None
                info = position.get("info")
                info = info if isinstance(info, dict) else {}
                position_symbol = str(
                    position.get("symbol")
                    or info.get("symbol")
                    or ""
                ).upper()
                if position_symbol and position_symbol not in expected_symbols:
                    continue
                raw_quantities = [
                    position.get("contracts"),
                    position.get("amount"),
                    info.get("positionAmt"),
                ]
                parsed_quantities = []
                for raw_qty in raw_quantities:
                    if raw_qty is None:
                        continue
                    qty = float(raw_qty)
                    if not math.isfinite(qty):
                        return None
                    parsed_quantities.append(qty)
                if not parsed_quantities:
                    return None
                if any(abs(qty) > 1e-12 for qty in parsed_quantities):
                    return False
            return True
        except Exception as exc:
            logger.warning(
                "GATEWAY_VERIFY_FLAT_ERROR symbol=%s error=%s", symbol, exc,
            )
            return None

    async def reconcile_position(
        self,
        symbol: str,
        state_machine: PositionStateMachine,
        current_quote: float = 0.0,
        current_candle_open_time_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Reconcile local state machine with exchange position and stop-loss fills."""
        # 1. 乾跑模式下的止損命中模擬對帳
        if not is_live_trading_allowed():
            if state_machine.status == PositionStatus.OPEN and state_machine.current_position:
                pos = state_machine.current_position
                sl_hit = False
                exit_price = pos.stop_loss_price
                from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
                from core.services.paper_dual_trend_policy import (
                    _minute_open_timestamp_ms,
                    position_entry_candle_open_time_ms,
                )

                entry_bar_ms = position_entry_candle_open_time_ms(pos)
                current_bar_ms = _minute_open_timestamp_ms(
                    current_candle_open_time_ms or int(time.time() * 1000),
                )
                same_entry_bar = (
                    entry_bar_ms is None
                    or current_bar_ms is None
                    or entry_bar_ms == current_bar_ms
                )
                if (
                    POSITION_HARD_STOPS_ENABLED
                    and not same_entry_bar
                    and pos.side == Side.LONG
                    and pos.stop_loss_price is not None
                    and float(pos.stop_loss_price) > 0
                    and current_quote > 0
                    and current_quote <= float(pos.stop_loss_price)
                ):
                    sl_hit = True
                    exit_price = min(float(pos.stop_loss_price), current_quote)
                elif (
                    POSITION_HARD_STOPS_ENABLED
                    and not same_entry_bar
                    and pos.side == Side.SHORT
                    and pos.stop_loss_price is not None
                    and float(pos.stop_loss_price) > 0
                    and current_quote > 0
                    and current_quote >= float(pos.stop_loss_price)
                ):
                    sl_hit = True
                    exit_price = max(float(pos.stop_loss_price), current_quote)

                if sl_hit:
                    pnl = (
                        (exit_price - pos.entry_price)
                        if pos.side == Side.LONG
                        else (pos.entry_price - exit_price)
                    ) * pos.qty
                    close_reason = _reconciled_stop_close_reason(pos, pnl)
                    state_machine.on_close_completed(
                        realized_pnl=pnl, reason=close_reason,
                    )
                    await self.cancel_active_stop_loss(symbol)
                    logger.warning(
                        "🛑 [ORDER_GATEWAY_DRY_RUN_SL_TRIGGERED] symbol=%s side=%s stop=%.6f quote=%.6f pnl=%.4f consecutive_losses=%d status=%s cooldown_left=%d",
                        symbol, pos.side.value, pos.stop_loss_price, current_quote, pnl,
                        state_machine.consecutive_losses, state_machine.status.value, state_machine.cooldown_remaining_bars,
                    )
                    return {
                        "reconciled": True,
                        "event": "STOP_LOSS_TRIGGERED",
                        "realized_pnl": pnl,
                        "reason": close_reason,
                        "status": state_machine.status.value,
                        "entry_price": pos.entry_price,
                        "exit_price": exit_price,
                        "qty": pos.qty,
                        "side": pos.side.value,
                        "open_timestamp_ms": getattr(pos, "open_timestamp_ms", None),
                        "entry_reason": (pos.extra or {}).get("entry_reason", ""),
                        "position_id": (pos.extra or {}).get("position_id"),
                    }
            return {"reconciled": False, "event": "DRY_RUN_IN_SYNC"}

        # 2. 實盤模式下的持倉與止損對帳
        if not self.exchange:
            return {"reconciled": False, "event": "NO_EXCHANGE"}

        try:
            exchange_pos = await self.fetch_position(symbol)
            _raw_contracts = float(exchange_pos.get("contracts") or exchange_pos.get("amount") or 0.0) if exchange_pos else 0.0
            # ── 殘留零頭容錯（2026-11-29）：名義價值 < 5 USDT 視為完全平倉 ────
            _mark_price = float(
                (exchange_pos or {}).get("markPrice")
                or (exchange_pos or {}).get("info", {}).get("markPrice")
                or current_quote
                or 0.0
            )
            _residual_notional = _raw_contracts * _mark_price
            if _raw_contracts > 0 and _residual_notional < 5.0:
                logger.info(
                    "⚠️ [ORDER_GATEWAY_DUST_VETO] 殘留零頭 qty=%.6f notional=%.4f USDT < 5 USDT，視為完全平倉。symbol=%s",
                    _raw_contracts, _residual_notional, symbol,
                )
                _raw_contracts = 0.0  # 強制視為空倉
            # ────────────────────────────────────────────────────────────────────
            is_exchange_open = _raw_contracts > 0

            # 狀況 A: 本地狀態機認為有倉位，但交易所已無倉位 (STOP_MARKET 觸發或外部平倉)
            if state_machine.status == PositionStatus.OPEN and state_machine.current_position and not is_exchange_open:
                pos = state_machine.current_position
                sl_id = self.get_active_stop_loss(symbol)
                exit_price = (
                    float(pos.stop_loss_price)
                    if (pos.stop_loss_price is not None and float(pos.stop_loss_price) > 0)
                    else (current_quote or pos.entry_price)
                )

                if sl_id and hasattr(self.exchange, "fetch_order"):
                    try:
                        sl_order = await self.exchange.fetch_order(sl_id, symbol)
                        if sl_order and sl_order.get("status") in ("closed", "filled"):
                            exit_price = float(sl_order.get("average") or sl_order.get("price") or exit_price)
                    except Exception as err:
                        logger.warning("GATEWAY_FETCH_SL_ORDER_WARN symbol=%s id=%s error=%s", symbol, sl_id, err)

                pnl = (
                    (exit_price - pos.entry_price)
                    if pos.side == Side.LONG
                    else (pos.entry_price - exit_price)
                ) * pos.qty

                close_reason = _reconciled_stop_close_reason(pos, pnl)
                state_machine.on_close_completed(
                    realized_pnl=pnl, reason=close_reason,
                )
                self._active_stop_losses.pop(symbol, None)

                logger.warning(
                    "🔄 [RECONCILIATION_SYNC] symbol=%s 偵測到交易所持倉歸零（STOP_MARKET觸發或外部平倉），狀態機同步平倉 exit_price=%.6f pnl=%.4f consecutive_losses=%d status=%s cooldown_left=%d",
                    symbol, exit_price, pnl, state_machine.consecutive_losses,
                    state_machine.status.value, state_machine.cooldown_remaining_bars,
                )
                return {
                    "reconciled": True,
                    "event": "EXTERNAL_OR_SL_CLOSED",
                    "realized_pnl": pnl,
                    "reason": close_reason,
                    "status": state_machine.status.value,
                    "entry_price": pos.entry_price,
                    "exit_price": exit_price,
                    "qty": pos.qty,
                    "side": pos.side.value,
                    "open_timestamp_ms": getattr(pos, "open_timestamp_ms", None),
                    "entry_reason": (pos.extra or {}).get("entry_reason", ""),
                    "position_id": (pos.extra or {}).get("position_id"),
                }

            # 狀況 B: 雙方持倉均存在，更新最新標記價格與浮盈
            elif state_machine.status == PositionStatus.OPEN and state_machine.current_position and is_exchange_open:
                pos = state_machine.current_position
                mark_price = float(exchange_pos.get("markPrice") or current_quote or pos.mark_price)
                if mark_price > 0:
                    pos.mark_price = mark_price
                    diff = (mark_price - pos.entry_price) if pos.side == Side.LONG else (pos.entry_price - mark_price)
                    pos.unrealized_pnl = diff * pos.qty

            return {"reconciled": False, "event": "LIVE_IN_SYNC"}

        except Exception as exc:
            logger.error("❌ RECONCILIATION_ERROR symbol=%s error=%s", symbol, exc)
            return {"reconciled": False, "error": str(exc)}

    async def execute_intent(
        self,
        intent: TradeIntent,
        position: Optional[PositionSnapshot] = None,
        current_price: Optional[float] = None,
    ) -> OrderResult:
        """Translate high-level TradeIntent into low-level orders with risk checks."""
        if intent.intent_type == IntentType.NONE:
            return OrderResult(
                success=True, order_id="", symbol=intent.symbol,
                side="", order_type="", qty=0.0, status="SKIPPED",
                message="Intent is NONE",
            )

        async with self._execution_lock:
            # 1. 處理開倉請求 (OPEN_LONG / OPEN_SHORT)
            if intent.is_open:
                if CLOSE_ONLY_MODE:
                    logger.warning("🛡️ [GATEWAY_BLOCKED] CLOSE_ONLY_MODE 啟用中，拒絕開倉: %s", intent.symbol)
                    return OrderResult(
                        success=False, order_id="", symbol=intent.symbol,
                        side=intent.side.value if intent.side else "",
                        order_type="MARKET", qty=0.0, status="REJECTED",
                        message="BLOCKED_CLOSE_ONLY_MODE",
                    )

                # 防滑點保護 (Slippage Check)
                intent_extra = getattr(intent, "extra", {}) or {}
                effective_price = current_price if (current_price and current_price > 0) else intent_extra.get("quote_price")
                post_exit_5m_context = intent_extra.get("post_exit_5m_short_to_long")
                if (
                    intent_extra.get("htf_only") is True
                    or str(intent_extra.get("entry_authority") or "").upper() == "HTF_ONLY"
                ):
                    from core.gates.htf_trend_lock import (
                        evaluate_5m_cycle_start_entry_window,
                    )

                    allowed, block_reason, _ = evaluate_5m_cycle_start_entry_window(
                        intent_extra.get("raw_df"),
                        intent_extra.get("frame_5m"),
                        side=intent.side.value if intent.side else "",
                        quote_timestamp=intent_extra.get("quote_timestamp"),
                    )
                    if not allowed:
                        reason = block_reason or "BLOCKED_5M_ENTRY_WINDOW_INVALID"
                        logger.warning(
                            "ORDER_GATE_5M_ENTRY_WINDOW_BLOCKED symbol=%s side=%s reason=%s",
                            intent.symbol, intent.side.value if intent.side else "", reason,
                        )
                        return OrderResult(
                            success=False, order_id="", symbol=intent.symbol,
                            side=intent.side.value if intent.side else "",
                            order_type="MARKET", qty=0.0, status="REJECTED",
                            message=reason,
                        )
                if isinstance(post_exit_5m_context, dict):
                    if intent.side != Side.LONG:
                        reason = "BLOCKED_POST_EXIT_5M_SHORT_TO_LONG_INVALID_SIDE"
                        return OrderResult(
                            success=False, order_id="", symbol=intent.symbol,
                            side=intent.side.value if intent.side else "",
                            order_type="MARKET", qty=0.0, status="REJECTED",
                            message=reason,
                        )
                    from core.services.post_exit_reentry_guard import (
                        evaluate_post_short_close_5m_long_gate,
                    )

                    allowed, block_reason, current_evidence = (
                        evaluate_post_short_close_5m_long_gate(
                            closed_side=post_exit_5m_context.get("exit_side"),
                            exit_reason=post_exit_5m_context.get("exit_reason"),
                            exit_timestamp_ms=post_exit_5m_context.get("exit_timestamp_ms"),
                            exit_5m_bar_ms=post_exit_5m_context.get("exit_5m_bar_ms"),
                            frame_1m=intent_extra.get("raw_df"),
                            frame_5m=intent_extra.get("frame_5m"),
                            quote=effective_price or intent.price,
                        )
                    )
                    try:
                        signal_bar_ms = float(post_exit_5m_context.get("bar_5m_ms"))
                        current_bar_ms = float(current_evidence.get("bar_5m_ms", 0.0))
                    except (TypeError, ValueError, OverflowError):
                        allowed = False
                        signal_bar_ms = current_bar_ms = 0.0
                    if not allowed or current_bar_ms < signal_bar_ms:
                        reason = block_reason or "BLOCKED_POST_EXIT_5M_SIGNAL_STALE"
                        logger.warning(
                            "ORDER_GATE_POST_EXIT_5M_RECHECK_BLOCKED symbol=%s side=%s reason=%s",
                            intent.symbol, intent.side.value if intent.side else "", reason,
                        )
                        return OrderResult(
                            success=False, order_id="", symbol=intent.symbol,
                            side=intent.side.value if intent.side else "",
                            order_type="MARKET", qty=0.0, status="REJECTED",
                            message=reason,
                        )
                from core.services.lobster_5m_policy import (
                    evaluate_lobster_3m1m_entry,
                    lobster_quote_timestamp_is_fresh,
                    lobster_5m_state_entry_authorized,
                    lobster_5m_policy_enabled,
                )
                if lobster_5m_policy_enabled(intent.symbol) and not (
                    intent_extra.get("manual_entry") is True
                    or "MANUAL" in str(intent.reason or "").upper()
                ):
                    supplied = (
                        intent_extra.get("lobster_3m1m_state_entry")
                        or intent_extra.get("lobster_5m_state_entry")
                    )
                    frame_1m = intent_extra.get("raw_df")
                    frame_3m = intent_extra.get("frame_3m")
                    frame_5m = intent_extra.get("frame_5m")
                    if frame_5m is None:
                        frame_5m = (
                            getattr(frame_1m, "attrs", {}).get("df_5m")
                            if frame_1m is not None else None
                        )
                    quote_timestamp = (
                        intent_extra.get("quote_timestamp")
                        or intent_extra.get("quote_timestamp_ms")
                    )
                    try:
                        authorized_side, block_reason, verified = evaluate_lobster_3m1m_entry(
                            frame_1m, frame_3m,
                            float(effective_price or intent.price or 0.0),
                            frame_5m=frame_5m,
                            quote_timestamp=quote_timestamp,
                            last_entry_5m_bar_ms=int(
                                intent_extra.get("last_lobster_5m_entry_bar_ms") or 0
                            ),
                            symbol=intent.symbol,
                        )
                    except (TypeError, ValueError, OverflowError):
                        authorized_side, block_reason, verified = None, "BLOCKED_LOBSTER_FINAL_RECHECK_INVALID", {}
                    intent_side_str = intent.side.value if intent.side else ""
                    _fresh_ok = lobster_quote_timestamp_is_fresh(quote_timestamp)
                    _supplied_ok = (
                        isinstance(supplied, dict)
                        and supplied.get("valid") is True
                        and supplied.get("side") == intent_side_str
                    )
                    _sig_or_track_ok = bool(
                        isinstance(supplied, dict)
                        and (
                            verified.get("signal_id") == supplied.get("signal_id")
                            or (
                                verified.get("entry_track")
                                and verified.get("entry_track") == supplied.get("entry_track")
                            )
                        )
                    )
                    if not (
                        _supplied_ok
                        and _fresh_ok
                        and authorized_side == intent_side_str
                        and _sig_or_track_ok
                    ):
                        logger.warning(
                            "ORDER_GATE_LOBSTER_FINAL_VETO symbol=%s side=%s reason=%s fresh=%s supplied=%s auth_side=%s sig_ok=%s",
                            intent.symbol, intent_side_str or "NONE",
                            block_reason or "BLOCKED_LOBSTER_SIGNAL_CHANGED",
                            _fresh_ok, _supplied_ok, authorized_side, _sig_or_track_ok,
                        )
                        return OrderResult(
                            success=False, order_id="", symbol=intent.symbol,
                            side=intent.side.value if intent.side else "",
                            order_type="MARKET", qty=0.0, status="REJECTED",
                            message=block_reason or "BLOCKED_LOBSTER_SIGNAL_CHANGED",
                        )
                if effective_price and effective_price > 0 and intent.price > 0:
                    slippage = abs(effective_price - intent.price) / intent.price
                    if slippage > self.slippage_tolerance_pct:
                        logger.warning(
                            "🛑 [GATEWAY_SLIPPAGE_BLOCKED] 開倉滑點超標: symbol=%s intent_price=%.6f quote=%.6f slippage=%.4f > tol=%.4f",
                            intent.symbol, intent.price, effective_price, slippage, self.slippage_tolerance_pct,
                        )
                        return OrderResult(
                            success=False, order_id="", symbol=intent.symbol,
                            side=intent.side.value if intent.side else "",
                            order_type="MARKET", qty=0.0, status="REJECTED",
                            message=f"EXCESSIVE_SLIPPAGE_{slippage:.4f}_EXCEEDS_{self.slippage_tolerance_pct:.4f}",
                        )

                # 自動確保逐倉模式與槓桿上限已設定
                if intent.symbol not in self._symbol_margins:
                    await self.setup_symbol_margin(
                        symbol=intent.symbol,
                        leverage=self.default_leverage,
                        margin_type=self.default_margin_type,
                    )

                order_side = "BUY" if intent.intent_type == IntentType.OPEN_LONG else "SELL"
                qty = (intent.amount_usdt / intent.price) if intent.price > 0 else 0.0
                if not math.isfinite(qty) or qty <= 0:
                    logger.warning(
                        "🛑 [GATEWAY_ZERO_QTY_BLOCKED] symbol=%s amount_usdt=%.4f price=%.6f",
                        intent.symbol, float(intent.amount_usdt or 0.0), float(intent.price or 0.0),
                    )
                    return OrderResult(
                        success=False, order_id="", symbol=intent.symbol,
                        side=order_side, order_type="MARKET", qty=0.0, status="REJECTED",
                        message="ZERO_OR_NEGATIVE_ORDER_QTY",
                    )

                # 暴險硬上限保護
                notional = qty * intent.price
                if notional > self.max_order_usdt:
                    logger.critical(
                        "🛑 [GATEWAY_RISK_LIMIT] 下單金額 %.2f USDT 超過上限 %.2f USDT",
                        notional, self.max_order_usdt,
                    )
                    return OrderResult(
                        success=False, order_id="", symbol=intent.symbol,
                        side=order_side, order_type="MARKET", qty=qty, status="REJECTED",
                        message=f"EXCEEDS_MAX_ORDER_USDT_{self.max_order_usdt}",
                    )

                order_res = await self.place_order(
                    symbol=intent.symbol,
                    side=order_side,
                    order_type="MARKET",
                    qty=qty,
                    price=intent.price,
                    params={"reason": intent.reason},
                )

                # 開倉成交後：僅在 POSITION_HARD_STOPS_ENABLED 啟用時才補掛交易所原生 STOP_MARKET 止損單
                from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
                sl_price = 0.0
                if order_res.success and POSITION_HARD_STOPS_ENABLED:
                    sl_price = float(intent.suggested_sl_price or 0.0)
                    if sl_price <= 0:
                        ref_px = float(getattr(order_res, "price", 0.0) or intent.price or 0.0)
                        if ref_px > 0:
                            is_long_entry = (intent.side == Side.LONG) if intent.side else (order_side == "BUY")
                            sl_price = ref_px * (0.978 if is_long_entry else 1.022)
                if order_res.success and POSITION_HARD_STOPS_ENABLED and sl_price > 0:
                    await self.cancel_active_stop_loss(intent.symbol)
                    sl_res = await self.place_stop_loss(
                        symbol=intent.symbol,
                        side=intent.side.value if intent.side else order_side,
                        qty=order_res.qty,
                        stop_price=sl_price,
                    )
                    if sl_res.success:
                        self._active_stop_losses[intent.symbol] = sl_res.order_id
                        order_res.raw_response["stop_loss_order_id"] = sl_res.order_id
                        order_res.raw_response["stop_price"] = sl_price
                        if not is_live_trading_allowed():
                            logger.info(
                                "🛡️ [ORDER_GATEWAY_DRY_RUN] 開倉成交，模擬補掛 STOP_MARKET 止損: symbol=%s stop_price=%.6f qty=%.4f sl_order_id=%s",
                                intent.symbol, sl_price, order_res.qty, sl_res.order_id,
                            )
                        else:
                            logger.info(
                                "🛡️ [GATEWAY_STOP_LOSS_PLACED] symbol=%s stop_price=%.6f qty=%.4f sl_order_id=%s",
                                intent.symbol, sl_price, order_res.qty, sl_res.order_id,
                            )

                return order_res

            # 2. 處理平倉請求 (CLOSE_ALL / CLOSE_PARTIAL)
            if intent.is_close:
                if not position or position.qty <= 0.0 or position.status not in (PositionStatus.OPEN, PositionStatus.CLOSING):
                    return OrderResult(
                        success=False, order_id="", symbol=intent.symbol,
                        side="", order_type="MARKET", qty=0.0, status="REJECTED",
                        message="NO_ACTIVE_POSITION_TO_CLOSE",
                    )

                # 防滑點保護
                intent_extra = getattr(intent, "extra", {}) or {}
                effective_price = current_price if (current_price and current_price > 0) else intent_extra.get("quote_price")
                if effective_price and effective_price > 0 and intent.price > 0:
                    slippage = abs(effective_price - intent.price) / intent.price
                    if slippage > self.slippage_tolerance_pct:
                        from core.gates.true_pivot_gate import is_urgent_safety_exit_reason

                        if is_urgent_safety_exit_reason(intent.reason):
                            logger.warning(
                                "⚠️ [GATEWAY_EMERGENCY_SLIPPAGE_BYPASS] "
                                "symbol=%s reason=%s intent_price=%.6f quote=%.6f "
                                "slippage=%.4f > tol=%.4f; sending market close",
                                intent.symbol, intent.reason, intent.price,
                                effective_price, slippage, self.slippage_tolerance_pct,
                            )
                        else:
                            logger.warning(
                                "🛑 [GATEWAY_SLIPPAGE_BLOCKED] 平倉滑點超標: symbol=%s intent_price=%.6f quote=%.6f slippage=%.4f > tol=%.4f",
                                intent.symbol, intent.price, effective_price, slippage, self.slippage_tolerance_pct,
                            )
                            return OrderResult(
                                success=False, order_id="", symbol=intent.symbol,
                                side="", order_type="MARKET", qty=0.0, status="REJECTED",
                                message=f"EXCESSIVE_SLIPPAGE_{slippage:.4f}_EXCEEDS_{self.slippage_tolerance_pct:.4f}",
                            )

                close_side = "SELL" if position.side == Side.LONG else "BUY"

                if intent.intent_type == IntentType.CLOSE_ALL:
                    # 全平持倉：首先撤銷/清理既有的 STOP_MARKET 止損單
                    await self.cancel_active_stop_loss(intent.symbol)
                    result = await self.place_order(
                        symbol=intent.symbol,
                        side=close_side,
                        order_type="MARKET",
                        qty=position.qty,
                        price=intent.price,
                        params={"reduceOnly": True, "reason": intent.reason},
                    )
                    if result.is_dry_run:
                        return result
                    fill_tolerance = max(1e-12, position.qty * 1e-8)
                    if (
                        not result.success
                        or result.filled_qty < position.qty - fill_tolerance
                    ):
                        result.success = False
                        if result.filled_qty > 0:
                            result.status = "PARTIALLY_FILLED"
                        elif result.status not in {"REJECTED", "FAILED", "ERROR"}:
                            result.status = "UNKNOWN"
                        result.message = result.message or "CLOSE_FILL_NOT_CONFIRMED"
                        return result
                    flat = await self.verify_position_flat(intent.symbol)
                    if flat is not True:
                        result.success = False
                        result.status = "POSITION_REMAINS" if flat is False else "UNKNOWN"
                        result.message = (
                            "EXCHANGE_POSITION_REMAINS_AFTER_CLOSE"
                            if flat is False
                            else "EXCHANGE_FLAT_STATE_UNCONFIRMED"
                        )
                    return result

                elif intent.intent_type == IntentType.CLOSE_PARTIAL:
                    close_qty = float(
                        (getattr(intent, "extra", {}) or {}).get("close_qty")
                        or position.qty * min(1.0, max(0.01, intent.close_ratio))
                    )
                    if not math.isfinite(close_qty) or close_qty <= 0 or close_qty >= position.qty:
                        return OrderResult(
                            success=False, order_id="", symbol=intent.symbol,
                            side=close_side, order_type="MARKET", qty=0.0,
                            status="REJECTED", message="INVALID_PARTIAL_CLOSE_QUANTITY",
                        )
                    if self.exchange is not None:
                        try:
                            from core.services.order_sizing import validate_partial_close_qty
                            close_qty = validate_partial_close_qty(
                                self.exchange, intent.symbol, position.qty,
                                close_qty, price=effective_price,
                            )
                        except (ValueError, TypeError, KeyError) as exc:
                            return OrderResult(
                                success=False, order_id="", symbol=intent.symbol,
                                side=close_side, order_type="MARKET", qty=0.0,
                                status="REJECTED", message=str(exc),
                            )
                    res = await self.place_order(
                        symbol=intent.symbol,
                        side=close_side,
                        order_type="MARKET",
                        qty=close_qty,
                        price=intent.price,
                        params={"reduceOnly": True, "reason": intent.reason},
                    )
                    # 部分平倉成功後，調整剩餘部位的 STOP_MARKET 止損單數量
                    if res.success:
                        remaining_qty = max(0.0, position.qty - close_qty)
                        await self.cancel_active_stop_loss(intent.symbol)
                        sl_price = intent.suggested_sl_price or position.stop_loss_price
                        if sl_price > 0 and remaining_qty > 0:
                            sl_res = await self.place_stop_loss(
                                symbol=intent.symbol,
                                side=position.side.value,
                                qty=remaining_qty,
                                stop_price=sl_price,
                            )
                            if sl_res.success:
                                self._active_stop_losses[intent.symbol] = sl_res.order_id
                                res.raw_response["adjusted_stop_loss_order_id"] = sl_res.order_id
                                if not is_live_trading_allowed():
                                    logger.info(
                                        "🔭 [ORDER_GATEWAY_DRY_RUN] 部分平倉，調整 STOP_MARKET 止損數量: symbol=%s new_qty=%.4f sl_price=%.6f",
                                        intent.symbol, remaining_qty, sl_price,
                                    )
                    return res

            return OrderResult(
                success=False, order_id="", symbol=intent.symbol,
                side="", order_type="", qty=0.0, status="UNKNOWN_INTENT",
            )

    async def place_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        qty: float,
        price: Optional[float] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> OrderResult:
        """Low-level order placement enforcing universal live safety kill-switches."""
        params = dict(params or {})
        side = side.upper()
        order_type = order_type.upper()

        # ── 物理電閘攔截 ──
        if not is_live_trading_allowed():
            mock_id = f"dry_run_{int(time.time() * 1000)}"
            logger.info(
                "🔭 [ORDER_GATEWAY_DRY_RUN] 觀測下單委託: symbol=%s side=%s type=%s qty=%.4f price=%s params=%s",
                symbol, side, order_type, qty, price, json.dumps(params, ensure_ascii=False),
            )
            return OrderResult(
                success=True,
                order_id=mock_id,
                symbol=symbol,
                side=side,
                order_type=order_type,
                qty=qty,
                price=price or 0.0,
                status="FILLED",
                is_dry_run=True,
                message="DRY_RUN_SIMULATED_FILL",
                requested_qty=qty,
                filled_qty=qty,
            )

        if not self.exchange or not hasattr(self.exchange, "create_order"):
            return OrderResult(
                success=False, order_id="", symbol=symbol,
                side=side, order_type=order_type, qty=qty, status="FAILED",
                message="EXCHANGE_INSTANCE_NOT_CONFIGURED",
            )

        try:
            market_sym = to_binance_usdm_symbol(symbol)
            ccxt_side = "buy" if side == "BUY" else "sell"
            ccxt_type = order_type.lower()

            # 精度與步進格式化 (Format to LOT_SIZE and PRICE_FILTER)
            formatted_qty = qty
            formatted_price = price
            formatted_params = dict(params or {})

            if hasattr(self.exchange, "amount_to_precision"):
                try:
                    formatted_qty = float(self.exchange.amount_to_precision(market_sym, qty))
                except Exception:
                    pass

            if price is not None and hasattr(self.exchange, "price_to_precision"):
                try:
                    formatted_price = float(self.exchange.price_to_precision(market_sym, price))
                except Exception:
                    pass

            if "stopPrice" in formatted_params and hasattr(self.exchange, "price_to_precision"):
                try:
                    formatted_params["stopPrice"] = float(self.exchange.price_to_precision(market_sym, formatted_params["stopPrice"]))
                except Exception:
                    pass

            resp = await self.exchange.create_order(
                market_sym, ccxt_type, ccxt_side, formatted_qty, formatted_price, formatted_params,
            )
            info = resp.get("info") if isinstance(resp.get("info"), dict) else {}
            raw_status = str(resp.get("status") or info.get("status") or "ACK").upper()
            raw_filled = resp.get("filled")
            if raw_filled is None:
                raw_filled = info.get("executedQty")
            try:
                filled_qty = float(raw_filled) if raw_filled is not None else 0.0
            except (TypeError, ValueError, OverflowError):
                filled_qty = 0.0
            if not math.isfinite(filled_qty) or filled_qty < 0:
                filled_qty = 0.0
            avg_px = float(resp.get("average") or info.get("avgPrice") or resp.get("price") or 0.0)
            ref_px = float(formatted_price or price or 0.0)
            if avg_px <= 0:
                avg_px = ref_px
            elif ref_px > 0 and abs(avg_px - ref_px) / ref_px > 0.2:
                logger.warning(
                    "🛑 [GATEWAY_PRICE_SANITY_REJECT] symbol=%s parsed_px=%.6f ref_px=%.6f (>20%% diff); trying fetch_my_trades",
                    symbol, avg_px, ref_px,
                )
                fallback_px = 0.0
                if hasattr(self.exchange, "fetch_my_trades"):
                    try:
                        recent_trades = await self.exchange.fetch_my_trades(market_sym, limit=5)
                        order_id = str(resp.get("id") or "")
                        for t in reversed(recent_trades or []):
                            if (not order_id or str(t.get("order") or "") == order_id) and float(t.get("price") or 0.0) > 0:
                                cand = float(t["price"])
                                if abs(cand - ref_px) / ref_px <= 0.2:
                                    fallback_px = cand
                                    break
                    except Exception:
                        pass
                avg_px = fallback_px if fallback_px > 0 else ref_px
            if order_type == "MARKET":
                fill_tolerance = max(1e-12, formatted_qty * 1e-8)
                fully_filled = (
                    raw_filled is not None
                    and filled_qty >= formatted_qty - fill_tolerance
                    and raw_status in {"CLOSED", "FILLED"}
                )
                if fully_filled:
                    return OrderResult(
                    success=True,
                    order_id=str(resp.get("id") or ""),
                    symbol=symbol,
                    side=side,
                    order_type=order_type,
                    qty=filled_qty,
                    price=avg_px,
                    status="FILLED",
                    is_dry_run=False,
                    message="LIVE_MARKET_ORDER_FILLED",
                    raw_response=resp,
                    requested_qty=formatted_qty,
                    filled_qty=filled_qty,
                    )
                if filled_qty > 0:
                    normalized_status = "PARTIALLY_FILLED"
                elif raw_status in {"REJECTED", "CANCELED", "CANCELLED", "EXPIRED"}:
                    normalized_status = "FAILED"
                else:
                    normalized_status = "UNKNOWN"
                return OrderResult(
                    success=False,
                    order_id=str(resp.get("id") or ""),
                    symbol=symbol,
                    side=side,
                    order_type=order_type,
                    qty=filled_qty,
                    price=avg_px,
                    status=normalized_status,
                    is_dry_run=False,
                    message=f"MARKET_FILL_UNCONFIRMED_{raw_status}",
                    raw_response=resp,
                    requested_qty=formatted_qty,
                    filled_qty=filled_qty,
                )
            return OrderResult(
                success=True,
                order_id=str(resp.get("id") or ""),
                symbol=symbol,
                side=side,
                order_type=order_type,
                qty=float(resp.get("amount") or formatted_qty),
                price=avg_px,
                status=raw_status,
                is_dry_run=False,
                message="LIVE_ORDER_PLACED",
                raw_response=resp,
                requested_qty=formatted_qty,
                filled_qty=filled_qty,
            )
        except Exception as exc:
            logger.error("❌ GATEWAY_ORDER_FAILED symbol=%s error=%s", symbol, exc)
            return OrderResult(
                success=False, order_id="", symbol=symbol,
                side=side, order_type=order_type, qty=0.0, status="UNKNOWN",
                message=f"ORDER_EXCEPTION: {type(exc).__name__}: {exc}",
                requested_qty=qty,
            )

    async def cancel_order(self, symbol: str, order_id: str) -> bool:
        """Cancel pending order by ID."""
        if self._active_stop_losses.get(symbol) == order_id:
            self._active_stop_losses.pop(symbol, None)

        if not is_live_trading_allowed():
            logger.info("🔭 [ORDER_GATEWAY_DRY_RUN] 觀測撤單委託: symbol=%s order_id=%s", symbol, order_id)
            return True

        if not self.exchange or not hasattr(self.exchange, "cancel_order"):
            return False

        try:
            market_sym = to_binance_usdm_symbol(symbol)
            await self.exchange.cancel_order(order_id, market_sym)
            return True
        except Exception as exc:
            logger.error("❌ GATEWAY_CANCEL_FAILED symbol=%s order_id=%s error=%s", symbol, order_id, exc)
            return False

    async def place_stop_loss(
        self,
        symbol: str,
        side: str,
        qty: float,
        stop_price: float,
    ) -> OrderResult:
        """Place exchange-native STOP_MARKET protection order."""
        close_side = "SELL" if side.upper() in ("LONG", "BUY") else "BUY"
        params = {"stopPrice": stop_price, "reduceOnly": True, "workingType": "MARK_PRICE"}
        return await self.place_order(
            symbol=symbol,
            side=close_side,
            order_type="STOP_MARKET",
            qty=qty,
            price=None,
            params=params,
        )
