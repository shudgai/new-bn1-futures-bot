
import asyncio
import os
import csv
import io
import json
import time
import math
import logging
import numpy as np
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi import Depends, FastAPI, HTTPException, Header, Request
from fastapi.responses import HTMLResponse, FileResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Any, Dict, Optional


def numpy_safe(obj):
    """遞迴將 numpy scalar / ndarray 轉成 Python 原生型別，
    確保 FastAPI JSONResponse 不因 numpy.int64 / float64 拋出 ValueError。"""
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        # JSON 不支援 NaN/Inf，改為 null
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return [numpy_safe(x) for x in obj.tolist()]
    if isinstance(obj, dict):
        return {k: numpy_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [numpy_safe(x) for x in obj]
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj
from core.config import (
    CHANNEL_WATERFALL_BODY_ATR,
    ENABLE_PROFIT_LOCK,
    LOBSTER_ENTRY_EMA_PERIOD, LOBSTER_MAX_1M_KC_EXTENSION_ATR,
    MIN_EMA7_SLOPE_PCT, MIN_CHANNEL_WIDTH_PCT,
    PORT, PAPER_TRADING, USE_DEMO_TRADING, ENTRY_SUBMISSION_ENABLED, DEFAULT_SYMBOLS, LEVERAGE, SIGNAL_LEVERAGE_CAPS,
    DRY_RUN, TRADING_ENABLED,
    TAKER_FEE_RATE, SLIPPAGE_PCT, MAX_SLOTS, CONTINUOUS_PIVOT_ONLY, PIVOT_LONG_ONLY,
    get_effective_slot_count,
)
from core.engine import engine
from core.symbol_aliases import (
    is_lobster_symbol, to_binance_usdm_symbol, to_canonical_display_symbol,
)
from core.paper_account import PaperAccount, get_taipei_now_str
from core.trade_history_analysis import TradeHistoryAnalyzer
from services.ma3_pivot_analysis import analyze_ma3_pivots
from core.services.market_data_service import fetch_klines as fetch_chart_klines
from core.services.dashboard_control_auth import require_dashboard_control_origin

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
logger = logging.getLogger(__name__)


def effective_runtime_environment() -> str:
    if PAPER_TRADING:
        return "paper_trading"
    return "binance_demo_trading" if USE_DEMO_TRADING else "binance_live"


def trade_date_str(trade: dict) -> str:
    """交易 id 是毫秒級 unix timestamp，trade['time'] 沒有年份無法拿來篩選日期，故用 id 換算台北時區日期"""
    return datetime.fromtimestamp(trade.get("id", 0) / 1000, TAIPEI_TZ).strftime("%Y-%m-%d")


def excel_text(value) -> str:
    """避免 Excel 將交易 ID/時間自動轉成科學記號或日期數值。"""
    return "" if value is None else f"'{value}"


app = FastAPI(title="Binance Futures Bot 2.0")

def _step4_state_machines():
    """Load persisted Step 4 positions before building API snapshots."""
    state_machines = getattr(engine, "_step4_state_machines", None)
    if not isinstance(state_machines, dict):
        state_machines = {}
        engine._step4_state_machines = state_machines
    try:
        import glob
        from core.models.trading_types import PositionStateMachine

        for path in glob.glob(os.path.join("data", "state_machine_*.json")):
            loaded = PositionStateMachine.load_from_file(path)
            if loaded is not None and loaded.symbol not in state_machines:
                state_machines[loaded.symbol] = loaded
    except (OSError, ValueError, TypeError):
        logger.exception("STEP4_STATE_API_RESTORE_FAILED")
    return state_machines


def _paper_account_tracker():
    """Return the resumed Step 4 ledger used by every account API response."""
    tracker = getattr(engine, "_paper_tracker", None)
    if tracker is None:
        from core.models.paper_account_tracker import PaperAccountTracker
        tracker = engine._paper_tracker = PaperAccountTracker(auto_resume=True)
    return tracker


def _step4_position_has_confirmed_open_ledger(symbol: str, state_machine: Any) -> bool:
    """Expose Step4-only positions only when the paper ledger confirms the fill."""
    position = getattr(state_machine, "current_position", None)
    if (
        position is None
        or not getattr(position, "is_active", False)
        or str(getattr(getattr(state_machine, "status", None), "value", "")).upper()
        != "OPEN"
    ):
        return False
    extra = getattr(position, "extra", None)
    extra = extra if isinstance(extra, dict) else {}
    uid = str(
        getattr(state_machine, "position_uid", "")
        or extra.get("position_uid") or extra.get("position_id") or ""
    )
    side = str(getattr(position.side, "value", position.side) or "").upper()
    try:
        qty = abs(float(position.qty))
        entry_price = float(position.entry_price)
    except (TypeError, ValueError, OverflowError, AttributeError):
        return False
    if (
        not uid or side not in ("LONG", "SHORT")
        or not all(math.isfinite(value) and value > 0 for value in (qty, entry_price))
    ):
        return False

    try:
        records = _paper_account_tracker().get_open_position_records()
    except Exception:
        return False
    matches = []
    canonical = to_canonical_display_symbol(symbol)
    for record in records:
        record_symbol = to_canonical_display_symbol(str(getattr(record, "symbol", "") or ""))
        record_uid = str(
            getattr(record, "position_uid", None)
            or getattr(record, "position_id", None) or ""
        )
        record_extra = getattr(record, "extra", None)
        record_extra = record_extra if isinstance(record_extra, dict) else {}
        partial_close = (
            str(getattr(record, "record_type", "")).upper() == "CLOSE"
            and str(record_extra.get("action", "")).upper() == "CLOSE_PARTIAL"
        )
        snapshot = record_extra.get("position_snapshot") if partial_close else None
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        record_type = "OPEN" if partial_close and snapshot else str(
            getattr(record, "record_type", "")
        ).upper()
        try:
            record_qty = abs(float(snapshot.get("qty", 0.0) if partial_close else getattr(record, "qty", 0.0)))
            record_entry = float(snapshot.get("entry_price", 0.0) if partial_close else getattr(record, "entry_price", 0.0))
        except (TypeError, ValueError, OverflowError):
            continue
        if (
            record_symbol == canonical
            and record_uid == uid
            and record_type == "OPEN"
            and str(getattr(record, "execution_status", "CONFIRMED")).upper() == "CONFIRMED"
            and str(snapshot.get("side", getattr(record, "side", "")) if partial_close else getattr(record, "side", "")).upper() == side
            and math.isclose(record_qty, qty, rel_tol=1e-8, abs_tol=1e-8)
            and math.isclose(record_entry, entry_price, rel_tol=1e-8, abs_tol=1e-10)
        ):
            matches.append(record)
    return len(matches) == 1


def _account_balance_snapshot() -> dict:
    """Read the balance ledger used by the active execution path.

    In paper mode Step 4 is the strategy runner that creates and settles the
    displayed dry-run positions. Its persisted tracker is therefore the source
    of truth for the UI balance; the legacy PaperAccount stays at its seed
    balance because Step 4 does not settle trades into it.
    """
    if PAPER_TRADING:
        tracker = _paper_account_tracker()
        wallet = float(tracker.current_balance)
        reserved_margin = 0.0
        for symbol, sm in _step4_state_machines().items():
            if not _step4_position_has_confirmed_open_ledger(symbol, sm):
                continue
            pos = getattr(sm, "current_position", None)
            leverage = max(float(getattr(pos, "leverage", 5.0) or 5.0), 1.0)
            reserved_margin += float(pos.entry_price) * float(pos.qty) / leverage
        available = max(0.0, wallet - reserved_margin)
        if PORT == 8006:
            account = engine.account
            account_wallet = float(account.get_wallet_balance())
            account_available = float(account.get_available_balance())
            wallet = min(wallet, account_wallet)
            available = min(available, account_available)
        return {
            "balance": round(wallet, 2),
            "available_balance": round(max(0.0, available), 2),
            "realized_pnl": round(float(tracker.total_realized_pnl), 4),
            "source": "paper_8006_conservative_ledgers" if PORT == 8006 else "step4_paper_tracker",
        }

    account = engine.account
    wallet_fn = getattr(account, "get_wallet_balance", None)
    available_fn = getattr(account, "get_available_balance", None)
    wallet = float(wallet_fn()) if callable(wallet_fn) else float(getattr(account, "balance", 0.0))
    available = float(available_fn()) if callable(available_fn) else float(getattr(account, "balance", wallet))
    realized = float(getattr(account, "realized_pnl", 0.0))
    return {
        "balance": round(wallet, 2),
        "available_balance": round(available, 2),
        "realized_pnl": round(realized, 4),
        "source": "engine_account",
    }


def _settle_manual_close_into_tracker(
    *, symbol: str, side: str, entry_price: float, qty: float,
    close_price: float, close_reason: str,
    open_timestamp_ms: float = 0.0,
    position_id: Optional[str] = None,
) -> None:
    """手動平倉結算：與自動交易共用同一 PaperAccountTracker 帳務。

    以與 legacy PaperAccount 一致的滑點與手續費公式計算淨損益，
    精確累加至 total_realized_pnl 與 current_balance，確保看板即時同步。
    open_timestamp_ms 傳入開倉時間（毫秒），供 K 線圖 marker 正確定位。
    """
    if not qty or not entry_price or not close_price:
        return
    try:
        tracker = _paper_account_tracker()
    except Exception:
        return
    try:
        exec_close_price = (
            close_price * (1 - SLIPPAGE_PCT) if side == "LONG"
            else close_price * (1 + SLIPPAGE_PCT)
        )
        raw_pnl = (
            (exec_close_price - entry_price) * qty if side == "LONG"
            else (entry_price - exec_close_price) * qty
        )
        close_fee = qty * exec_close_price * TAKER_FEE_RATE
        extra: Dict[str, Any] = {"source": "MANUAL"}
        if open_timestamp_ms and open_timestamp_ms > 0:
            extra["open_timestamp_ms"] = open_timestamp_ms
        if position_id:
            extra["action"] = "CLOSE_ALL"
        tracker.on_realized_pnl(
            symbol=symbol,
            side=side,
            entry_price=entry_price,
            exit_price=exec_close_price,
            qty=qty,
            realized_pnl=raw_pnl,
            reason=close_reason,
            extra=extra,
            close_fee=close_fee,
            position_id=position_id or None,
            position_uid=position_id or None,
            trade_uid=f"{position_id}:CLOSE" if position_id else None,
        )
    except Exception as exc:
        logger.warning(f"Manual close tracker settlement failed for {symbol}: {exc}")


def _resolve_manual_close_sm_and_uid(symbol: str, pre_position_uid: str):
    """Resolve the Step 4 state machine and position_id for a manual close.

    Returns ``(sm_or_None, position_id_or_"")``. Prefers the account
    position's own ``position_uid``/``position_id``, then the state machine,
    then the tracker's single open ledger record (raw symbol, then canonical).
    """
    sm = None
    try:
        machines = _step4_state_machines()
    except Exception:
        machines = {}
    if isinstance(machines, dict):
        if symbol in machines:
            sm = machines[symbol]
        else:
            for _key, machine in machines.items():
                if getattr(machine, "symbol", None) == symbol:
                    sm = machine
                    break
            if sm is None:
                try:
                    from core.symbol_aliases import to_canonical_display_symbol
                    canon_target = to_canonical_display_symbol(symbol)
                    for _key, machine in machines.items():
                        try:
                            if to_canonical_display_symbol(
                                str(getattr(machine, "symbol", "") or _key)
                            ) == canon_target:
                                sm = machine
                                break
                        except Exception:
                            continue
                except Exception:
                    pass
    position_id = str(pre_position_uid or "")
    if not position_id and sm is not None:
        position_id = str(getattr(sm, "position_uid", "") or "")
    if not position_id and sm is not None:
        cur = getattr(sm, "current_position", None)
        extra = getattr(cur, "extra", None) or {}
        position_id = str(
            extra.get("position_id") or extra.get("position_uid")
            or getattr(sm, "position_uid", "") or ""
        )
    if not position_id:
        try:
            tracker = _paper_account_tracker()
            candidates = tracker.get_open_position_records(symbol)
            if not candidates:
                try:
                    from core.symbol_aliases import to_canonical_display_symbol
                    canon_target = to_canonical_display_symbol(symbol)
                    candidates = [
                        record for record in tracker.get_open_position_records()
                        if to_canonical_display_symbol(
                            str(getattr(record, "symbol", "") or "")
                        ) == canon_target
                    ]
                except Exception:
                    pass
            if len(candidates) == 1:
                position_id = str(getattr(candidates[0], "position_id", "") or "")
        except Exception:
            pass
    return sm, position_id


def _apply_manual_close_step4_cleanup(
    *, symbol: str, sm: Any, side: str, entry_price: float, qty: float,
    close_price: float,
) -> None:
    """Close the Step 4 state machine and clear manual-review flags on manual close.

    The manual-close click is the explicit unlock the 2026-11-29 reconciliation
    safety rule requires. Without this, the stale Step 4 ``current_position``
    keeps the entry gate locked (BLOCKED_STEP4_POSITION_OR_CLOSE_IN_PROGRESS) and
    the dashboard 當前損益 / K-line entry line keep ticking, while residual
    manual-review flags keep the pipeline halted.
    """
    account = engine.account
    try:
        if sm is not None and getattr(sm, "current_position", None) is not None:
            exec_close_price = 0.0
            if close_price:
                exec_close_price = (
                    close_price * (1 - SLIPPAGE_PCT) if side == "LONG"
                    else close_price * (1 + SLIPPAGE_PCT)
                )
            if exec_close_price > 0 and entry_price and qty:
                raw_pnl = (
                    (exec_close_price - entry_price) * qty if side == "LONG"
                    else (entry_price - exec_close_price) * qty
                )
                net_pnl = raw_pnl - qty * exec_close_price * TAKER_FEE_RATE
            else:
                net_pnl = 0.0
            sm.on_close_completed(
                realized_pnl=net_pnl,
                reason="手動平倉",
                exit_price=exec_close_price,
            )
            sm.position_uid = ""
    except Exception as exc:
        logger.warning(f"Manual close Step 4 state-machine cleanup failed for {symbol}: {exc}")
    # Clear account-level flags (explicit unlock required by the safety rule).
    try:
        account.manual_review = False
        account.reconciliation_required = False
        account.manual_review_reason = ""
        if hasattr(account, "save_state"):
            account.save_state()
    except Exception as exc:
        logger.warning(f"Manual close account flag cleanup failed for {symbol}: {exc}")
    # Clear CAS + SM flags so the next reconcile derives all-absent (reconciled).
    try:
        exec_store = getattr(engine, "_sqlite_exec_store", None)
        if exec_store is not None:
            from core.symbol_aliases import to_canonical_display_symbol
            canon = to_canonical_display_symbol(symbol)
            try:
                exec_store.clear_manual_review(canon)
            except Exception:
                pass
            try:
                cas = exec_store.get_cas_state(canon)
                exec_store.update_cas_state(
                    canon,
                    expected_revision=int(cas["revision"]),
                    position_uid="",
                    side="",
                    status="NONE",
                    last_exit_reason="手動平倉",
                )
            except Exception:
                pass
    except Exception as exc:
        logger.warning(f"Manual close CAS cleanup failed for {symbol}: {exc}")
    # Discard any in-progress entry/close markers so the next loop is unlocked.
    for _attr in ("_step4_entry_in_progress", "_step4_close_in_progress", "_paper_entry_in_progress"):
        for _values in (getattr(engine, _attr, None), getattr(engine.account, _attr, None)):
            if isinstance(_values, set):
                _values.discard(symbol)
                try:
                    from core.symbol_aliases import to_canonical_display_symbol
                    _values.discard(to_canonical_display_symbol(symbol))
                except Exception:
                    pass


def visible_symbols():
    """Include persisted Step 4 positions as well as account positions."""
    step4_symbols = [
        symbol for symbol, sm in _step4_state_machines().items()
        if _step4_position_has_confirmed_open_ledger(symbol, sm)
    ]
    return list(dict.fromkeys([
        *DEFAULT_SYMBOLS,
        *engine.account.positions.keys(),
        *step4_symbols,
    ]))


def visible_tickers():
    """只回傳目前牌面與持倉，避免輪替後的舊價格快取留在介面。"""
    result = {}
    for symbol in visible_symbols():
        canonical_symbol = to_binance_usdm_symbol(symbol)
        ticker_keys = [
            symbol,
            f"{symbol}:USDT",
            canonical_symbol,
            canonical_symbol.removesuffix(":USDT"),
        ]
        if is_lobster_symbol(symbol):
            ticker_keys.extend((
                "LOBSTER/USDT",
                "LOBSTER/USDT:USDT",
                "龍蝦/USDT",
                "龍蝦/USDT:USDT",
                "龙虾/USDT",
                "龙虾/USDT:USDT",
            ))
        price = next(
            (engine.tickers[key] for key in ticker_keys if engine.tickers.get(key) is not None),
            None,
        )
        if price is None:
            position = engine.account.positions.get(symbol, {})
            price = position.get("mark_price") or position.get("entry_price")
        if price is not None:
            result[symbol] = price
    return result


def configured_trade_amount() -> float:
    """Return the configured margin target for the active account."""
    if PAPER_TRADING and PORT == 8006:
        from core.config import paper_8006_margin_budget

        snapshot = _account_balance_snapshot()
        return paper_8006_margin_budget(
            float(snapshot.get("balance") or 0.0),
        )
    wallet_balance = engine.account.get_wallet_balance()
    return max(0.0, float(wallet_balance)) * 0.98


def _position_pnl(position: dict, current_price: float) -> tuple[float, float]:
    entry = float(position.get("entry_price") or 0.0)
    quantity = float(position.get("qty") or 0.0)
    current_price = float(current_price)
    if not all(
        math.isfinite(value) and value > 0
        for value in (entry, quantity, current_price)
    ):
        raise ValueError("Position PnL requires finite positive prices and quantity")

    side = str(position.get("side") or "").upper()
    if side == "LONG":
        gross = (current_price - entry) * quantity
    elif side == "SHORT":
        gross = (entry - current_price) * quantity
    else:
        raise ValueError(f"Position PnL has invalid side: {side!r}")

    fees = (entry + current_price) * quantity * TAKER_FEE_RATE
    slippage = current_price * quantity * SLIPPAGE_PCT
    return gross, gross - fees - slippage


def _position_current_price(symbol: str, position: dict, tickers: dict) -> float:
    mark_price = position.get("mark_price")
    ticker_price = tickers.get(symbol)
    entry_price = position.get("entry_price")
    try:
        numeric_mark = float(mark_price)
        numeric_entry = float(entry_price)
    except (TypeError, ValueError, OverflowError):
        numeric_mark = 0.0
        numeric_entry = 0.0

    mark_is_entry_fallback = (
        numeric_mark > 0
        and numeric_entry > 0
        and math.isclose(numeric_mark, numeric_entry, rel_tol=1e-12, abs_tol=0.0)
    )
    price = (
        ticker_price
        if ticker_price is not None and (numeric_mark <= 0 or mark_is_entry_fallback)
        else mark_price
    )
    if price is None:
        price = entry_price
    try:
        current_price = float(price)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Position price is invalid for {symbol}") from exc
    if not math.isfinite(current_price) or current_price <= 0:
        raise ValueError(f"Position price is invalid for {symbol}")
    return current_price


def current_unrealized_pnl() -> float:
    tickers = visible_tickers()
    pnl = sum(
        _position_pnl(
            position,
            _position_current_price(symbol, position, tickers),
        )[0]
        for symbol, position in engine.account.positions.items()
    )
    account_symbols = set(engine.account.positions)
    for symbol, sm in _step4_state_machines().items():
        pos = getattr(sm, "current_position", None)
        if (
            symbol in account_symbols
            or not _step4_position_has_confirmed_open_ledger(symbol, sm)
            or pos is None
        ):
            continue
        price = _position_current_price(
            symbol, {"entry_price": pos.entry_price}, visible_tickers(),
        )
        diff = price - pos.entry_price if str(getattr(pos.side, "value", pos.side)) == "LONG" else pos.entry_price - price
        pnl += diff * pos.qty
    return pnl


def estimated_net_unrealized_pnl() -> float:
    """估算持倉按最新牌面價格平倉後，扣雙邊手續費與平倉滑價的淨利。"""
    tickers = visible_tickers()
    pnl = sum(
        _position_pnl(
            position,
            _position_current_price(symbol, position, tickers),
        )[1]
        for symbol, position in engine.account.positions.items()
    )
    account_symbols = set(engine.account.positions)
    for symbol, sm in _step4_state_machines().items():
        pos = getattr(sm, "current_position", None)
        if (
            symbol in account_symbols
            or not _step4_position_has_confirmed_open_ledger(symbol, sm)
            or pos is None
        ):
            continue
        price = _position_current_price(
            symbol, {"entry_price": pos.entry_price}, visible_tickers(),
        )
        side = str(getattr(pos.side, "value", pos.side)).upper()
        pnl += _position_pnl(
            {"side": side, "entry_price": pos.entry_price, "qty": pos.qty}, price,
        )[1]
    return pnl


def positions_with_triggers():
    """持倉列表附加手動平倉參考指標（跌破/站上均線、跌破前低/站上前高），
    純參考用途，不影響自動止損止利。"""
    import math
    result = []
    tickers = visible_tickers()
    for symbol, pos in engine.account.positions.items():
        merged = dict(pos)
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        lobster_5m_policy = lobster_5m_policy_enabled(symbol)
        merged["lobster_5m_policy"] = lobster_5m_policy
        meta = engine.account.position_meta.get(symbol, {})
        if lobster_5m_policy:
            state_machines = getattr(engine, "_step4_state_machines", {})
            state_machine = state_machines.get(symbol) if isinstance(state_machines, dict) else None
            snapshot = getattr(state_machine, "current_position", None)
            extra = getattr(snapshot, "extra", {}) if snapshot is not None else {}
            from core.services.lobster_kc_exit_monitor import (
                LOBSTER_EXIT_STATE_KEY, exit_monitor_status,
            )
            merged["lobster_exit_monitor"] = exit_monitor_status(
                (extra.get(LOBSTER_EXIT_STATE_KEY) if isinstance(extra, dict) else None)
                or meta.get(LOBSTER_EXIT_STATE_KEY),
                has_position=True,
            )
        merged["trigger"] = engine.position_triggers.get(symbol, {"active": False, "reasons": []})
        
        # 確保前端能拿到最新的鎖利狀態 (從 meta 中還原，避免被 API refresh 覆蓋)
        if lobster_5m_policy:
            for key in (
                "tp", "atr_tp", "take_profit_price", "profit_lock_display_sl",
                "active_trailing_stop", "native_trailing_tier",
                "is_breakeven_moved", "profit_lock_usdt_armed",
            ):
                meta.pop(key, None)
            original_sl = float(
                pos.get("initial_sl") or meta.get("initial_sl")
                or pos.get("sl") or 0.0
            )
            merged["sl"] = original_sl
            merged["tp"] = 0.0
        if "channel_profit_protection" in meta:
            merged["channel_profit_protection"] = meta["channel_profit_protection"]
        
        entry = float(merged.get("entry_price") or 0.0)
        qty = float(merged.get("qty") or 0.0)
        current_price = _position_current_price(symbol, merged, tickers)
        gross_pnl, net_pnl = _position_pnl(merged, current_price)
        merged["pnl_price"] = current_price
        merged["unrealized_pnl"] = gross_pnl
        merged["estimated_net_unrealized_pnl"] = net_pnl

        # 即時計算 ROI 階梯鎖利。API 與執行引擎共用同一狀態，避免 UI 顯示過期階數。
        if lobster_5m_policy:
            net_lock_state = {}
            for key in (
                "net_roi_profit_lock_state", "gross_profit_lock_state",
                "staged_profit_lock_state", "profit_lock_display_label",
                "locked_profit_usdt", "locked_roi_floor", "locked_roi_pct",
                "trailing_profit_lock_armed", "profit_lock_usdt_armed",
                "fixed_profit_lock_ladder", "channel_profit_protection",
            ):
                pos.pop(key, None)
                merged.pop(key, None)
        else:
            from core.services.lobster_5m_policy import lobster_5m_policy_enabled
            if lobster_5m_policy_enabled(symbol):
                from core.services.exits.lobster_three_layer_exit import compute_ladder_lock_state
                from core.services.exits.tick_hard_stop import _compute_net_roe
                side_str = str(merged.get("side") or pos.get("side") or "").upper()
                entry_px = float(pos.get("entry_price") or merged.get("entry_price") or 0.0)
                lev = float(pos.get("leverage") or merged.get("leverage") or 5.0) or 5.0
                curr_net = _compute_net_roe(side_str, entry_px, float(current_price or entry_px), lev)
                existing_lock = pos.get("net_roi_profit_lock_state") or {}
                prev_peak = float(pos.get("peak_net_roe") or existing_lock.get("peak_net_roi") or 0.0)
                peak_net = max(prev_peak, curr_net)
                tier, floor = compute_ladder_lock_state(
                    peak_net,
                    float(existing_lock.get("locked_roi_floor") or 0.0),
                    int(existing_lock.get("tier") or 0),
                )
                net_lock_state = {
                    "rule": "LADDER_7_TIER",
                    "tier": tier,
                    "peak_net_roi": round(peak_net, 4),
                    "locked_roi_floor": floor,
                    "current_net_roi": round(curr_net, 4),
                    "armed": tier >= 1,
                    "initial_margin": float(pos.get("initial_margin") or merged.get("margin") or 0.0),
                }
            else:
                from core.services.exits.staged_profit_lock import update_net_roi_profit_lock_state
                net_lock_state = update_net_roi_profit_lock_state(
                    pos, current_price, merged.get("side"),
                ) or {}
        if not net_lock_state:
            _extra_lock = (pos.get("extra") or {}).get("net_roi_profit_lock_state")
            if isinstance(_extra_lock, dict) and _extra_lock:
                net_lock_state = dict(_extra_lock)
            else:
                from core.services.exits.lobster_three_layer_exit import (
                    compute_position_net_roi_pct,
                    compute_step_lock_tier_and_floor,
                )
                _curr_roi = compute_position_net_roi_pct(merged, float(current_price or 0.0))
                if _curr_roi is not None and math.isfinite(_curr_roi):
                    _hist_px = float(
                        (merged.get("highest_price") if str(merged.get("side") or "").upper() == "LONG" else merged.get("lowest_price"))
                        or 0.0
                    )
                    _hist_roi = compute_position_net_roi_pct(merged, _hist_px) if _hist_px > 0 else None
                    _pk = max(
                        float(pos.get("peak_net_roi") or 0.0),
                        _curr_roi,
                        float(_hist_roi) if (_hist_roi is not None and math.isfinite(_hist_roi)) else 0.0,
                    )
                    _t, _ms, _fl = compute_step_lock_tier_and_floor(_pk)
                    net_lock_state = {
                        "active": _t > 0,
                        "tier": _t,
                        "peak_net_roi": round(_pk, 2),
                        "current_net_roi": round(_curr_roi, 2),
                        "locked_roi_floor": _fl,
                        "initial_margin": float(merged.get("margin") or 0.0),
                        "rule": (
                            f"無硬止損模式｜第{_t}階鎖利({int(_ms)}%保{int(_fl)}%)（峰值 +{_pk:.2f}% / 底線 +{_fl:.2f}%）"
                            if _t > 0 else f"無硬止損模式｜未啟動（峰值 +{_pk:.2f}% / 需達 +3.0%）"
                        ),
                    }
        pos["net_roi_profit_lock_state"] = net_lock_state
        # Keep the flattened fields the chart consumes aligned with the shared
        # lock state; older persisted values can otherwise mask a live lock.
        peak_net_roi = float(net_lock_state.get("peak_net_roi") or 0.0)
        current_net_roi = float(net_lock_state.get("current_net_roi") or 0.0)
        pos["peak_net_roi"] = peak_net_roi
        pos["locked_roi_floor"] = float(net_lock_state.get("locked_roi_floor") or 0.0)
        pos["current_net_roi"] = current_net_roi
        pos["net_roi_locked_floor"] = pos["locked_roi_floor"]
        meta["net_roi_profit_lock_state"] = net_lock_state
        merged["net_roi_profit_lock_state"] = net_lock_state
        locked_floor = float(net_lock_state.get("locked_roi_floor") or 0.0)
        margin = float(net_lock_state.get("initial_margin") or 0.0)
        merged["peak_net_roi"] = peak_net_roi
        merged["current_net_roi"] = current_net_roi
        merged["locked_roi_floor"] = locked_floor
        merged["net_roi_locked_floor"] = locked_floor
        merged["trailing_giveback_roe_pct"] = float(
            net_lock_state.get("trailing_giveback_roe_pct") or 0.0
        )
        merged["profit_lock_display_label"] = (
            f"淨 ROE 峰值 {net_lock_state.get('peak_net_roi', 0.0):.2f}% / "
            f"底線 {locked_floor:.2f}%" if locked_floor > 0 else "未啟動"
        )
        merged["locked_profit_usdt"] = margin * locked_floor / 100.0
        merged["locked_roi_pct"] = locked_floor
        merged["locked_phase"] = max(1, int((peak_net_roi - 10.0) // 5.0) + 1) if locked_floor > 0 else 0
        merged["trailing_profit_lock_armed"] = locked_floor > 0
        gross_lock_state = pos.get("gross_profit_lock_state", {}) or {}
        merged["gross_profit_lock_state"] = gross_lock_state

        # --- 開倉原因 ---
        meta = getattr(engine.account, "position_meta", {}).get(symbol, {})
        merged["entry_reason"] = (
            merged.get("entry_reason")
            or meta.get("entry_reason")
            or merged.get("reason")
            or meta.get("reason")
            or ""
        )
        
        # --- 止損止盈 ---
        if lobster_5m_policy:
            merged["sl"] = original_sl
            merged["tp"] = 0.0
        else:
            merged["sl"] = float(merged.get("sl") or meta.get("sl") or meta.get("active_stop_price") or meta.get("defense_line") or 0.0)
            merged["tp"] = float(merged.get("tp") or meta.get("tp") or 0.0)

        # --- ★ ATR 固定雙軌線（由 profit_protection_service 寫回 position）---
        merged["atr_tp"] = 0.0 if lobster_5m_policy else float(merged.get("atr_tp") or meta.get("atr_tp") or 0.0)
        merged["atr_sl"] = float(merged.get("atr_sl") or meta.get("atr_sl") or 0.0)


        merged["ratchet_floor"] = None
        merged["phase_info"] = f"第{gross_lock_state.get('level', 0)}階" if gross_lock_state.get("armed") else None

        result.append(merged)

    # Merge persisted Step 4 positions even when the legacy account has other
    # positions; prefer the account record if the same symbol exists in both.
    account_symbols = {str(pos.get("symbol") or symbol) for symbol, pos in engine.account.positions.items()}
    step4_sms = _step4_state_machines()
    if isinstance(step4_sms, dict):
        for symbol, sm in step4_sms.items():
            if (
                symbol not in account_symbols
                and _step4_position_has_confirmed_open_ledger(symbol, sm)
            ):
                if getattr(sm, "status", None) and getattr(sm.status, "value", None) == "OPEN":
                    pos = sm.current_position
                    if float(getattr(pos, "qty", 0.0) or 0.0) <= 0 or float(getattr(pos, "entry_price", 0.0) or 0.0) <= 0:
                        continue
                    current_price = _position_current_price(symbol, {"entry_price": pos.entry_price}, tickers)
                    if current_price <= 0:
                        current_price = float(pos.entry_price)
                    side_str = pos.side.value if hasattr(pos.side, "value") else str(pos.side)
                    diff = (current_price - pos.entry_price) if side_str == "LONG" else (pos.entry_price - current_price)
                    gross_pnl = diff * pos.qty
                    lev = max(float(getattr(pos, "leverage", 5.0) or 5.0), 1.0)
                    margin = round((pos.entry_price * pos.qty) / lev, 2)
                    roe_pct = (diff / pos.entry_price * lev * 100.0) if pos.entry_price > 0 else 0.0

                    # 整合 ROI 階梯鎖利標籤
                    pos_dict = {
                        "side": side_str,
                        "entry_price": pos.entry_price,
                        "margin": margin,
                        "qty": pos.qty,
                        "leverage": lev,
                        "open_timestamp": getattr(pos, "open_timestamp_ms", 0),
                        "highest_price": getattr(pos, "highest_price", getattr(pos, "extra", {}).get("highest_price")),
                        "lowest_price": getattr(pos, "lowest_price", getattr(pos, "extra", {}).get("lowest_price")),
                    }
                    _, estimated_net_pnl = _position_pnl(pos_dict, current_price)
                    from core.services.exits.staged_profit_lock import update_net_roi_profit_lock_state
                    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
                    lobster_5m_policy = lobster_5m_policy_enabled(symbol)
                    net_lock_state = (
                        {} if lobster_5m_policy else
                        update_net_roi_profit_lock_state(pos_dict, current_price, side_str) or {}
                    )
                    floor = float(net_lock_state.get("locked_roi_floor") or 0.0)
                    display_lbl = f"淨 ROE 峰值 {net_lock_state.get('peak_net_roi', 0.0):.2f}% / 底線 {floor:.2f}%" if floor > 0 else "未啟動"
                    peak_net_roi = float(net_lock_state.get("peak_net_roi") or 0.0)
                    lock_phase = max(1, int((peak_net_roi - 10.0) // 5.0) + 1) if floor > 0 else 0

                    result.append({
                        "symbol": symbol,
                        "lobster_5m_policy": lobster_5m_policy,
                        "side": side_str,
                        "entry_price": pos.entry_price,
                        "qty": pos.qty,
                        "leverage": lev,
                        "margin": margin,
                        "sl": getattr(pos, "stop_loss_price", 0.0),
                        "tp": getattr(pos, "take_profit_price", 0.0),
                        "unrealized_pnl": round(gross_pnl, 4),
                        "estimated_net_unrealized_pnl": round(estimated_net_pnl, 4),
                        "roe_pct": round(roe_pct, 2),
                        "pnl_price": current_price,
                        "entry_reason": getattr(pos, "extra", {}).get("entry_reason") or "順勢突破開倉",
                        "status": sm.status.value,
                        "trigger": {"active": False, "reasons": []},
                        "net_roi_profit_lock_state": net_lock_state,
                        "gross_profit_lock_state": {},
                        "profit_lock_display_label": display_lbl,
                        "locked_profit_usdt": margin * floor / 100.0,
                        "locked_roi_pct": floor,
                        "locked_phase": lock_phase,
                        "trailing_profit_lock_armed": floor > 0,
                        "phase_info": f"第{lock_phase}階" if floor > 0 else None,
                    })

    return result

def all_historical_trades():
    """匯總歷史成交明細：優先橋接 PaperAccountTracker 的持久化交易記錄，相容傳統 engine.account.trades"""
    records = []
    seen_open_events = set()
    # 1. 優先從 PaperAccountTracker (logs/paper_trades.jsonl) 載入真實的乾跑成交歷史
    tracker = _paper_account_tracker()
    log_file = getattr(tracker, "log_file_path", "logs/paper_trades.jsonl")
    from core.models.paper_account_tracker import resolve_log_file_path

    target_path = resolve_log_file_path(log_file)
    if os.path.exists(target_path):
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
            unclosed_opens = {}
            for line in lines:
                try:
                    data = json.loads(line)
                    sym = str(data.get("symbol") or "")
                    ts = int(data.get("timestamp") or 0)
                    dt = datetime.fromtimestamp(ts / 1000, TAIPEI_TZ) if ts > 0 else datetime.now(TAIPEI_TZ)
                    side = str(data.get("side") or "LONG").upper()
                    qty = float(data.get("qty") or 0.0)
                    pnl = float(data.get("realized_pnl") or 0.0)
                    entry_p = float(data.get("entry_price") or 0.0)
                    exit_p = float(data.get("exit_price") or entry_p)
                    amt = round(entry_p * qty / 5.0, 2)
                    extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
                    rec_type = str(data.get("record_type") or "").upper()
                    reason_str = str(data.get("reason") or "")
                    is_open_record = rec_type == "OPEN" or reason_str.upper() in ("OPEN_LONG", "OPEN_SHORT")
                    if is_open_record:
                        if ts > 0:
                            seen_open_events.add((sym, side, ts))
                            unclosed_opens.setdefault(sym, []).append(data)
                            records.append({
                                "id": ts,
                                "time": dt.strftime("%m/%d %H:%M:%S"),
                                "symbol": sym,
                                "action": f"OPEN_{side}",
                                "side": side,
                                "price": entry_p,
                                "qty": qty,
                                "amount": amt,
                                "fee": round(abs(pnl), 4) if pnl < 0 else 0.0,
                                "pnl": 0.0,
                                "status": "OPENED",
                                "leverage": 5.0,
                                "signal_score": None,
                                "reason": str(extra.get("entry_reason") or reason_str),
                                "sl": None,
                                "tp": None,
                            })
                        continue
                    # A completed trade's PnL must include both the entry and
                    # exit fee. OPEN fees are booked when the position is
                    # entered, so allocate that fee to the matching close row.
                    matched_open = None
                    allocated_open_fee = 0.0
                    partial_close = str(extra.get("action") or "").upper() == "CLOSE_PARTIAL"
                    open_queue = unclosed_opens.get(sym) or []
                    if open_queue:
                        matched_open = open_queue[0]
                        open_qty = max(float(matched_open.get("qty") or 0.0), 0.0)
                        open_fee_remaining = max(
                            -float(matched_open.get("realized_pnl") or 0.0), 0.0
                        )
                        close_fraction = min(1.0, qty / open_qty) if open_qty > 0 else 1.0
                        allocated_open_fee = open_fee_remaining * close_fraction
                        if partial_close and close_fraction < 1.0:
                            matched_open["qty"] = max(0.0, open_qty - qty)
                            matched_open["realized_pnl"] = -max(
                                0.0, open_fee_remaining - allocated_open_fee
                            )
                        else:
                            open_queue.pop(0)
                    else:
                        # 僅相容完全沒有 OPEN 紀錄之舊紀錄
                        open_ts = int(extra.get("open_timestamp_ms") or 0)
                        if open_ts > 0:
                            seen_open_events.add((sym, side, open_ts))
                            open_dt = datetime.fromtimestamp(open_ts / 1000, TAIPEI_TZ)
                            records.append({
                                "id": open_ts,
                                "time": open_dt.strftime("%m/%d %H:%M:%S"),
                                "symbol": sym,
                                "action": f"OPEN_{side}",
                                "side": side,
                                "price": entry_p,
                                "qty": qty,
                                "amount": amt,
                                "fee": 0.0,
                                "pnl": 0.0,
                                "status": "OPENED",
                                "leverage": 5.0,
                                "signal_score": None,
                                "reason": str(extra.get("entry_reason") or "開倉（歷史單配對）"),
                                "sl": None,
                                "tp": None,
                            })
                    close_fee = data.get("close_fee")
                    if close_fee is None:
                        close_fee = extra.get("close_fee")
                    if close_fee is None:
                        gross_pnl = (
                            (exit_p - entry_p) * qty
                            if side == "LONG"
                            else (entry_p - exit_p) * qty
                        )
                        close_fee = max(0.0, gross_pnl - pnl)
                    if matched_open is None and allocated_open_fee == 0.0:
                        # Older ledgers may have a CLOSE row but no OPEN row.
                        # Estimate its missing entry fee using the configured
                        # paper taker rate so its displayed net remains round-trip.
                        open_fee_hint = extra.get("open_fee")
                        if open_fee_hint is not None:
                            allocated_open_fee = max(float(open_fee_hint), 0.0)
                        else:
                            snapshot = extra.get("position_snapshot")
                            snapshot = snapshot if isinstance(snapshot, dict) else {}
                            precise_entry = float(snapshot.get("entry_price") or entry_p)
                            allocated_open_fee = max(
                                precise_entry * qty * TAKER_FEE_RATE, 0.0
                            )
                    records.append({
                        "id": ts,
                        "time": dt.strftime("%m/%d %H:%M:%S"),
                        "symbol": sym,
                        "action": f"CLOSE_{side}",
                        "side": side,
                        "price": exit_p,
                        "qty": qty,
                        "amount": amt,
                        "fee": round(float(close_fee), 4),
                        "pnl": round(pnl - allocated_open_fee, 4),
                        "status": "CLOSED",
                        "leverage": 5.0,
                        "signal_score": None,
                        "reason": reason_str,
                        "sl": None,
                        "tp": None,
                    })
                except Exception:
                    continue
        except Exception as e:
            logger.debug(f"[API] read paper_trades.jsonl error: {e}")

    # 2. 非紙交易模式相容傳統帳戶成交（紙交易以 logs/paper_trades.jsonl 統一持久化帳本為唯一準則）
    if not PAPER_TRADING:
        account_trades = getattr(engine.account, "trades", [])
        if account_trades:
            existing_ids = {r.get("id") for r in records if r.get("id")}
            for at in account_trades:
                at_id = at.get("id")
                if at_id and at_id not in existing_ids:
                    records.append(at)
                    existing_ids.add(at_id)

    for symbol, sm in _step4_state_machines().items():
        pos = getattr(sm, "current_position", None)
        if pos is None or not _step4_position_has_confirmed_open_ledger(symbol, sm):
            continue
        side = str(getattr(pos.side, "value", pos.side)).upper()
        open_ts = int(getattr(pos, "open_timestamp_ms", 0) or 0)
        open_key = (symbol, side, open_ts)
        if open_ts <= 0:
            continue
        matched = False
        for record in records:
            if (
                record.get("symbol") == symbol
                and record.get("action") == f"OPEN_{side}"
                and abs(int(record.get("id") or 0) - open_ts) < 5000
            ):
                leverage = max(float(pos.leverage or 1.0), 1.0)
                record.update({
                    "qty": float(pos.qty),
                    "amount": round(float(pos.entry_price) * float(pos.qty) / leverage, 2),
                    "status": "OPEN",
                    "leverage": leverage,
                    "sl": float(pos.stop_loss_price or 0.0),
                    "tp": float(pos.take_profit_price or 0.0),
                })
                matched = True
                break
        if matched:
            continue
        seen_open_events.add(open_key)
        open_dt = datetime.fromtimestamp(open_ts / 1000, TAIPEI_TZ)
        leverage = max(float(pos.leverage or 1.0), 1.0)
        records.append({
            "id": open_ts,
            "time": open_dt.strftime("%m/%d %H:%M:%S"),
            "symbol": symbol,
            "action": f"OPEN_{side}",
            "side": side,
            "price": float(pos.entry_price),
            "qty": float(pos.qty),
            "amount": round(float(pos.entry_price) * float(pos.qty) / leverage, 2),
            "fee": 0.0,
            "pnl": 0.0,
            "status": "OPEN",
            "leverage": leverage,
            "signal_score": None,
            "reason": str(pos.extra.get("entry_reason") or "順勢策略開倉"),
            "sl": float(pos.stop_loss_price or 0.0),
            "tp": float(pos.take_profit_price or 0.0),
        })

    if not records:
        records = list(engine.account.trades)
    else:
        # 新到舊排序 (id 為 timestamp 毫秒)
        records.sort(key=lambda x: x.get("id", 0), reverse=True)
    if records:
        records.sort(key=lambda x: x.get("id", 0), reverse=True)
    return records


def active_leverage_by_score():
    return {
        str(score): {
            symbol: engine.symbol_rotation.get_dynamic_leverage(symbol, score)
            for symbol in DEFAULT_SYMBOLS
        }
        for score in (70, 80, 100)
    }

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
BOT_PAUSED_FILE = os.path.join(os.path.dirname(WEB_DIR), "data", "bot_paused.flag")
BOT_SUPERVISOR_INTERVAL_SECONDS = 5.0
_bot_supervisor_task = None
_bot_control_lock = asyncio.Lock()
app.mount("/static", StaticFiles(directory=WEB_DIR), name="web-static")

# 圖表資料只供顯示，不能讓瀏覽器每秒的請求與交易循環爭用 Binance 額度。
# 成功資料短暫快取（1.0 秒保證即時圖表絲滑同步）；外部行情暫時失敗時則回傳最後一份資料，讓介面保持可用。
KLINE_CACHE_TTL_SECONDS = 0.5
_kline_cache = {}
_kline_inflight = {}

_rate_limit_cache = {}
_idempotency_cache = set()

class ManualOrderRequest(BaseModel):
    symbol: str
    side: str # LONG or SHORT
    amount: float = 0.0
    quantity: float = 0.0
    price: Optional[str] = None
    request_id: Optional[str] = None

class ManualCloseRequest(BaseModel):
    symbol: str


async def recover_bot_if_needed() -> bool:
    """Keep trading running, including after a legacy manual pause."""
    async with _bot_control_lock:
        if os.path.exists(BOT_PAUSED_FILE):
            os.remove(BOT_PAUSED_FILE)
        main_task = getattr(engine, "task", None)
        if engine.is_running and main_task is not None and not main_task.done():
            return False

        if engine.is_running:
            failure = "主交易任務已結束"
            if main_task is not None and main_task.done():
                try:
                    exc = main_task.exception()
                except asyncio.CancelledError:
                    exc = None
                if exc:
                    failure = f"主交易任務異常：{exc}"
            engine.account.log(f"⚠️ [自動恢復] {failure}，正在重新啟動", "WARNING")
            await engine.stop()
        else:
            engine.account.log("⚠️ [自動恢復] 偵測到機器人停止，正在重新啟動", "WARNING")
        await engine.start()
        engine.account.log("✅ [自動恢復] 機器人已重新啟動", "SUCCESS")
        return True


async def bot_supervisor_loop():
    while True:
        try:
            # Check immediately after startup so an unexpectedly stopped bot
            # is not left inactive for the first supervisor interval.
            await recover_bot_if_needed()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            engine.account.log(f"⚠️ [自動恢復] 本次重啟失敗，稍後重試：{exc}", "WARNING")
        await asyncio.sleep(BOT_SUPERVISOR_INTERVAL_SECONDS)


@app.on_event("startup")
async def startup_event():
    global _bot_supervisor_task
    from core.services.exits.hard_stop_service import price_atr_stop_disabled
    from core.services.exits.peak_trailing_exit import (
        FEE_BUFFER_ROI_PCT, BREATH_SPACE_ROI_PCT,
        STEP_SIZE_ROI_PCT, START_THRESHOLD_ROI_PCT,
    )
    from core.services.exits.htf_only_exit import POSITION_EXIT_POLICY_CONFIG
    from core.services.strategies.unified_entry_strategy import trend_continuation_reentry_ready
    cfg = POSITION_EXIT_POLICY_CONFIG
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    lobster_8006_enabled = lobster_5m_policy_enabled("龙虾/USDT")
    logger.warning(
        "POSITION_EXIT_POLICY=%s scope=%s "
        "price_atr_stops=%s ordinary_kc_reversal=%s "
        "exit_decision_timeframe=%s exit_confirmation=%s "
        "ordinary_exit_1m_enabled=%s meme_holding_timeframe=%s "
        "min_completed_held_bars_timeframe=%s htf_lock=%s "
        "disaster_exits=%s net_roe_profit_lock=%s "
        "profit_lock_start_net_roe=%s profit_lock_initial_floor_net_roe=%s "
        "profit_lock_stage_interval_net_roe=%s profit_lock_floor_increment_net_roe=%s "
        "profit_lock_fixed_giveback_percentage_points=%s",
        cfg["policy"],
        "OTHER_SYMBOLS_ONLY" if lobster_8006_enabled else "EXISTING_AND_NEW",
        "DISABLED" if price_atr_stop_disabled({}) else "ENABLED",
        cfg["ordinary_kc_reversal"],
        cfg["exit_decision_timeframe"],
        cfg["exit_confirmation"],
        str(cfg["ordinary_exit_1m_enabled"]).lower(),
        cfg["meme_holding_timeframe"],
        cfg["min_completed_held_bars_timeframe"],
        cfg["htf_lock"],
        cfg["disaster_exits"],
        cfg["net_roe_profit_lock"],
        cfg["profit_lock_start_net_roe"],
        cfg["profit_lock_initial_floor_net_roe"],
        cfg["profit_lock_stage_interval_net_roe"],
        cfg["profit_lock_floor_increment_net_roe"],
        cfg["profit_lock_fixed_giveback_percentage_points"],
    )
    if lobster_8006_enabled:
        lobster_position_hard_stop = (
            "DISABLED"
            if price_atr_stop_disabled({"symbol": "龙虾/USDT"})
            else "ENABLED"
        )
        logger.warning(
            "LOBSTER_5M_POLICY symbol=龙虾/USDT service_port=8006 "
            "entry=THREE_CLOSED_1M_ROLLING_MAPPED_5M_KC_MIDS_AND_1M_STRUCTURE "
            "15M_DIRECTIONAL_VETO=DISABLED doji_wick_filter=TURN_ALIGNED_WITHIN_0.5_ATR "
            "exit=CLOSED_1M_KC_ATR_OBSERVATION_WITH_CLOSED_3M_MIDLINE "
            "close_ratio=1.0 close_in_flight=ENABLED reduceOnly=ENABLED "
            "other_strategy_exits=DISABLED partial_tp=DISABLED "
            "profit_lock=%s "
            "legacy_5m_exit_unlock=DISABLED entry_candle_exit_lock=DISABLED "
            "position_hard_stop=%s account_circuit_breaker=UNCHANGED "
            "reentry=POST_EXIT_NEW_CLOSED_1M_SIGNAL "
            "outer_turn_exit=INDEPENDENT_FEE_AWARE",
            "ENABLED" if ENABLE_PROFIT_LOCK else "DISABLED",
            lobster_position_hard_stop,
        )
    logger.warning(
        "ENTRY_REVERSAL_POLICY authority=KC_OUTER_TURN_THEN_MA5_MA15_CROSS "
        "pivot_lookback=10_CLOSED_1M cross_age=0_TO_3_CLOSED_BARS "
        "candle=CONFIRMATION_COLOR channel_room_pct=12_IF_5M_AND_15M_CONFLUENT_ELSE_25 "
        "htf=5M_AND_15M_TREND_OR_TURN account_safety=REQUIRED"
    )
    logger.warning(
        "PEAK_TRAILING_ROI_LADDER_CONFIG fee_buffer_pct=%.1f breath_space_pct=%.1f "
        "step_size_pct=%.1f start_threshold_pct=%.1f lock_rule=ACCOUNT_BALANCE_GROSS_ROI_LADDER_V2 "
        "terminal_rail_reversal=1M_CLOSED_MA3_KC_TURN_AND_MA5_CROSS",
        FEE_BUFFER_ROI_PCT, BREATH_SPACE_ROI_PCT,
        STEP_SIZE_ROI_PCT, START_THRESHOLD_ROI_PCT,
    )
    logger.warning(
        "TREND_CONTINUATION_REENTRY_READY sides=LONG,SHORT confirmation=closed_1m "
        "filters=MA5_MA15+MA5_slope+KC_mid_slope+candle+MA5_close non_consolidating=true "
        "outer_rail_chase_exempt=true routine_cooldown_bars=0 websocket_spike_cooldown=3 "
        "validator=%s",
        trend_continuation_reentry_ready.__name__,
    )
    logger.warning(
        "MEME_MASTER_FUNNEL authority=MEME_GATE_ENTRY confirmation=ONE_CLOSED_1M_BAR "
        "body_long=0.8_PRECEDING_ATR body_short=0.7_PRECEDING_ATR "
        "early_long=0.4_PRECEDING_ATR early_long_ma5_gte_ma15=YES ordinary_hold=FIVE_FULL_BARS "
        "top_pivot_short=0.4_PRECEDING_ATR short_new_ma5_ma15_cross=REQUIRED "
        "bottom_v_long=0.5_PRECEDING_ATR long_new_ma5_ma15_cross=REQUIRED "
        "final_entry_gate=OUTER_TURN_MA5_MA15_CROSS+5M_15M scope=MAIN_FULL_PARTIAL "
        "open_crossing_required=NO macro_opposite=VETO ma5_ma15_chop_8=3 "
        "ma15_extension=1_ATR short_lower_extension=0.8_ATR long_expansion_upper_extension=1.2_ATR "
        "cooldown=TWO_FULL_POST_CLOSE_BARS ordinary_exit=1M_P3+5M_15M_REVERSE_LOCK "
        "disaster_exit=VERIFIED_LIVE_WATERFALL_1_5_PREVIOUS_ATR_AND_MIDDLE"
    )
    logger.warning(
        "MEME_LONG_V2 early=TRIGGER_1145_EARLY_BREAKOUT body=0.5_PRECEDING_ATR "
        "early_kc_lag_override=YES macro_bearish=VETO "
        "squeeze=TRIGGER_1148_SQUEEZE_BREAKOUT body=0.7_PRECEDING_ATR "
        "upper_extension=1.5_PRECEDING_ATR ma15_extension=1_PRECEDING_ATR "
        "closed_1m=REQUIRED short_policy=UNCHANGED wait=NOT_ACTIVATED"
    )
    try:
        await recover_bot_if_needed()
    except Exception as exc:
        engine.account.log(f"⚠️ [自動恢復] 啟動失敗，監督器將重試：{exc}", "WARNING")
    if _bot_supervisor_task is None or _bot_supervisor_task.done():
        _bot_supervisor_task = asyncio.create_task(bot_supervisor_loop())

@app.on_event("shutdown")
async def shutdown_event():
    global _bot_supervisor_task
    if _bot_supervisor_task is not None:
        _bot_supervisor_task.cancel()
        await asyncio.gather(_bot_supervisor_task, return_exceptions=True)
        _bot_supervisor_task = None
    # 程序真正關閉時才釋放交易所連線；網頁暫停機器人仍需保留行情連線，
    # 否則再次啟動會重用已關閉的 ccxt instance。
    await engine.stop(close_exchanges=True)

@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def get_index():
    index_file = os.path.join(WEB_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    return HTMLResponse("<h1>Binance Bot Web Dashboard Not Found</h1>")


def visible_system_logs():
    """保留一般歷史日誌，但幣訊號進度只顯示最新一組。"""
    logs = engine.account.logs[-200:]
    # 改用通用包含關係，支持 12, 16, 18 幣動態更新
    latest_progress_index = next(
        (index for index in range(len(logs) - 1, -1, -1)
         if "幣訊號進度]" in logs[index].get("text", "")),
        None,
    )
    return [
        log for index, log in enumerate(logs)
        if "幣訊號進度]" not in log.get("text", "")
        or index == latest_progress_index
    ][-50:]

def parse_intercept_info(reason: str) -> tuple[str, str]:
    """將攔截代碼轉譯為 (簡短標籤, 詳細說明) 供 K 線圖 Marker 與橫幅使用"""
    if not reason or reason in ("NONE", "PASSED", "FILLED"):
        return "", ""
    r = str(reason)
    if "WARMING_UP_DATA" in r:
        return "行情暖機中", "1M/3M/5M 已收線資料不足或不連續，資料完整前禁止開倉"
    if "PERMIT_EARLY_CHANNEL_A" in r:
        return "通道A早期點火開倉", "符合大週期放寬條件且 1M 中軌與 EMA5 脫離 ±5% 同步發散"
    if "BLOCK_LONG_EMA5_FLAT" in r:
        return "1M EMA5走平禁開多", "1M EMA5 斜率未達有效仰角門檻（橫盤走平），禁止開多"
    if "BLOCK_SHORT_EMA5_FLAT" in r:
        return "1M EMA5走平禁開空", "1M EMA5 斜率未達有效俯角門檻（橫盤走平），禁止開空"
    if "BLOCK_LONG_PRICE_BELOW_EMA5" in r:
        return "收盤或即時價位於EMA5下方禁多", "已收線收盤價或即時報價位於 1M EMA5 下方，禁止開多"
    if "BLOCK_SHORT_PRICE_ABOVE_EMA5" in r:
        return "收盤或即時價位於EMA5上方禁空", "已收線收盤價或即時報價位於 1M EMA5 上方，禁止開空"
    if "BLOCKED_EXTREME_LOW_VOL_COST_FLOOR" in r:
        return "1M通道寬度不足覆蓋基本手續費", "1M KC 通道總寬度不足覆蓋基本雙邊手續費成本，暫緩開倉"
    if "BLOCKED_NON_FLAT_POSITION_LOCK" in r:
        return "仍有持倉或未結算平倉單禁開新倉", "本地持倉尚未完全歸零或仍有未結算平倉單，禁止新開倉"
    if "PERMIT_EARLY_CHANNEL_B" in r:
        return "通道B強勢突破棕色線開倉", "單根收盤強勢突破棕色線（含防毛刺緩衝）且 1M 中軌與 EMA5 同向"
    if "HOLD_SHORT_ON_RED_CANDLE" in r:
        return "紅K延續暫緩平空", "已收線為紅 K 或十字線（賣壓延續中），暫緩平空繼續抱單"
    if "HOLD_LONG_ON_GREEN_CANDLE" in r:
        return "綠K延續暫緩平多", "已收線為綠 K 或十字線（買盤延續中），暫緩平多繼續抱單"
    if "HOLD_HTF_TREND_PROTECTED" in r:
        return "5M趨勢護航抱單", "5M 中軌仍與持倉順勢且未破結構防線，過濾 1M 洗盤繼續抱單"
    if "BLOCK_LONG_BELOW_1M_KC_MID" in r:
        return "未站穩1M中軌禁多", "已收線收盤價或 EMA5 未站穩於 1M KC 中軌上方，禁止開多"
    if "BLOCK_SHORT_ABOVE_1M_KC_MID" in r:
        return "未跌破1M中軌禁空", "已收線收盤價或 EMA5 未跌破於 1M KC 中軌下方，禁止開空"
    if "BLOCK_LONG_BEARISH_CANDLE" in r:
        return "紅K/十字線禁開多", "已收線 K 棒非陽線（close <= open），禁止開多"
    if "BLOCK_SHORT_BULLISH_CANDLE" in r:
        return "綠K/十字線禁開空", "已收線 K 棒非陰線（close >= open），禁止開空"
    if "FLIP_LONG_BLOCKED_SAME_BAR_LIMIT" in r:
        return "單根已反手攔截開多", "同一根 1M K 線已反手一次，禁止同根重複反手開多"
    if "FLIP_SHORT_BLOCKED_SAME_BAR_LIMIT" in r:
        return "單根已反手攔截開空", "同一根 1M K 線已反手一次，禁止同根重複反手開空"
    if "FLIP_LONG_BLOCKED_UNCLOSED_POS" in r:
        return "原倉未歸零攔截反手多", "原持倉尚未完全平倉歸零或本地帳本未清空，禁止反手開多"
    if "FLIP_SHORT_BLOCKED_UNCLOSED_POS" in r:
        return "原倉未歸零攔截反手空", "原持倉尚未完全平倉歸零或本地帳本未清空，禁止反手開空"
    if "FLIP_LONG_BLOCKED_NON_REVERSAL" in r:
        return "非結構反轉不反手開多", "平空原因為純止盈或緊急止損（非結構反轉），僅平倉不反手開多"
    if "FLIP_SHORT_BLOCKED_NON_REVERSAL" in r:
        return "非結構反轉不反手開空", "平多原因為純止盈或緊急止損（非結構反轉），僅平倉不反手開空"
    if "FLIP_LONG_BLOCKED_HTF_BEARISH" in r:
        return "5M未轉多攔截反手", "5M 中軌趨勢未轉向上或收盤未站穩緩衝上方，攔截逆勢反手開多"
    if "FLIP_SHORT_BLOCKED_HTF_BULLISH" in r:
        return "5M未轉空攔截反手", "5M 中軌趨勢未轉向下或收盤未跌破緩衝下方，攔截逆勢反手開空"
    if "FLIP_LONG_BLOCKED_FIREWALL" in r:
        return "未過防火牆攔截反手多", "反手開多未通過 ±8% 盤整/2x手續費防火牆或處於連虧冷卻期"
    if "FLIP_SHORT_BLOCKED_FIREWALL" in r:
        return "未過防火牆攔截反手空", "反手開空未通過 ±8% 盤整/2x手續費防火牆或處於連虧冷卻期"
    if "PERMIT_SYMMETRIC_FLIP_LONG" in r:
        return "結構反轉即時反手開多", "平空結構反轉且 5M 趨勢與防火牆全數通過，同根 K 線反手開多"
    if "PERMIT_SYMMETRIC_FLIP_SHORT" in r:
        return "結構反轉即時反手開空", "平多結構反轉且 5M 趨勢與防火牆全數通過，同根 K 線反手開空"
    if "EXIT_HIGH_ZONE_MOMENTUM_EXHAUSTION" in r:
        return "高檔動能竭盡鎖利平倉", "脫離成本進入波段獲利區後出現連續反向/吞噬K棒並破 1M KC 中軌與 EMA5，立即鎖利"
    if "BLOCKED_OVEREXTENDED_NO_CHASE_LONG" in r:
        return "乖離過大禁追多", "價格距 5M EMA5 超過 0.35% 或貼近 KC 上軌邊緣，等回踩再進場"
    if "BLOCKED_OVEREXTENDED_NO_CHASE_SHORT" in r:
        return "乖離過大禁追空", "價格距 5M EMA5 超過 0.35% 或貼近 KC 下軌邊緣，等反彈再進場"
    if "BYPASS_RATE_LIMIT_STRONG_TREND" in r:
        return "強趨勢豁免頻率上限", "5M KC 中軌與 5M EMA5 同步發散，強趨勢動能豁免 30m/60m 次數上限"
    if "BLOCK_LONG_UPPER_WICK_RESISTANCE" in r:
        return "長上影線阻力禁多", "當根 1M K 棒上影線超過實體 1.5 倍，防上方阻力禁開多"
    if "BLOCK_SHORT_LOWER_WICK_SUPPORT" in r:
        return "長下影線支撐禁空", "當根 1M K 棒下影線超過實體 1.5 倍，防下方支撐禁開空"
    if "EXIT_5M_EMA5_TURN" in r:
        return "5M EMA5轉向平倉", "5M EMA5 正式下彎／翻揚反轉，順勢平倉離場"
    if "BLOCK_5M_EMA_MID_NOT_READY" in r:
        return "5M中軌資料未就緒", "5M EMA 中軌資料不足或含 NaN，保守暫緩開倉"
    if "BLOCK_5M_EMA_MID_FLAT" in r:
        return "5M EMA中軌走平禁開", "5M EMA 中軌斜率未達最小有效方向門檻，禁止橫盤偷跑"
    if "BLOCK_5M_EMA_MID_OVEREXTENDED" in r:
        return "離5M中軌過遠禁追價", "價格與 5M EMA 中軌乖離超過 1.8 倍 5M ATR，禁止追高殺低"
    if "BLOCK_SPREAD_TOO_WIDE" in r:
        return "盤口價差過寬禁開", "買賣盤口價差過大，避免滑點吞噬利潤暫緩開倉"
    if "BLOCK_DAILY_MAX_LOSS" in r:
        return "單日虧損-8%熔斷", "當日（UTC+8）累計已實現淨虧損達 -8.0%，當日停止開新倉"
    if "EXIT_5M_EMA_MID_BREAK" in r:
        return "破5M EMA中軌結構平倉", "已收線 K 棒跌破/站上 5M EMA 中軌防線或斜率反轉，結構平倉"
    if "EXIT_CONSOLIDATION_TIMEOUT" in r:
        return "6根橫盤超時平倉", "連續 6 根 1M K 棒未創新高/新低且 5M 中軌斜率鈍化，超時離場"
    if "BLOCKED_FAKEOUT_SPIKE_PULLBACK" in r:
        return "暴衝後首根反色防假突破", "前1~2根出現 >=1.4 ATR 暴衝後緊接反向K棒，防假突破誘多/誘空禁止追單"
    if "EXIT_V3_PARTIAL_TP_50PCT" in r:
        return "V3外軌分批止盈(50%)+保本", "觸及 1M KC 外軌且淨 ROE >= +2.5%，先平 50% 鎖利並將剩餘倉位移至 +0.8% 保本"
    if "EXIT_V3_STAGNATION_EXIT" in r:
        return "V3停滯超時提前平倉", "持倉滿 18 根 1M K 線仍無動能推進 (|ROE| < 1.0%)，提前釋放資金離場"
    if "EXIT_TRUE_PEAK_PIVOT" in r:
        return "真峰頂三點樞紐平多", "波段浮盈展開(>=+2%)後出現三點真峰頂反轉確認，及時於峰頂平多鎖利"
    if "EXIT_TRUE_VALLEY_PIVOT" in r:
        return "真谷底三點樞紐平空", "波段浮盈展開(>=+2%)後出現三點真谷底反轉確認，及時於谷底平空鎖利"
    if "SHORT_WATERFALL_PROFIT_LOCK" in r:
        return "空單急跌反彈鎖利平空", "空單急跌啟動加速鎖利後快速反彈站回 3M/5M EMA7，立刻市價鎖利平空"
    if "SHORT_TRAIL_LOCK_EXIT" in r:
        return "空單急跌移動鎖利平空", "空單急跌拉緊移動鎖利線後回撤觸線，立刻市價平空鎖住獲利"
    if "LONG_WATERFALL_BREAKDOWN_EXIT" in r:
        return "多單急跌破位加速認錯", "多單遇 3M 級別急跌大瀑布且跌破 3M/5M 均線群與中軌，立刻平多停損不硬扛"
    if "LONG_BLOCKED_EMA_EXTENDED_UP" in r:
        return "EMA向上乖離過大禁多", "價格與 3M EMA7 / 5M EMA7 / 5M EMA10 向上乖離過大，禁止追高開多"
    if "SHORT_BLOCKED_EMA_EXTENDED_DOWN" in r:
        return "EMA向下乖離過大禁空", "價格與 3M EMA7 / 5M EMA7 / 5M EMA10 向下乖離過大，禁止追空"
    if "LONG_BLOCKED_EMA_BEARISH_PRESSURE" in r:
        return "EMA空頭壓制禁多", "3M EMA7 在 5M EMA10 下方走弱或價格受壓於均線群下方，禁止開多"
    if "SHORT_BLOCKED_EMA_BULLISH_SUPPORT" in r:
        return "EMA多頭支撐禁空", "3M EMA7 在 5M EMA10 上方走強或價格位於均線群上方支撐，禁止開空"
    if "LONG_BLOCKED_EMA_CROSS_DOWN" in r:
        return "3M EMA7剛下穿轉弱禁多", "3M EMA7 由上往下穿破 5M EMA7/10 動能轉弱，禁止立即開多"
    if "SHORT_BLOCKED_EMA_CROSS_UP" in r:
        return "3M EMA7剛上穿轉強禁空", "3M EMA7 由下往上穿破 5M EMA7/10 動能轉強，禁止立即開空"
    if "BLOCKED_EMA_NEAR_KC_MID" in r:
        return "EMA糾纏貼近中軌禁開", "3M EMA7 / 5M EMA7 / 5M EMA10 價差極小且緊貼 3M KC 中軌，震盪模糊區禁開"
    if "EXIT_3M_STRUCTURE_BREAK" in r:
        return "結構破壞平倉", "3M KC 中軌反轉且 3M 收盤明確破線確認，執行結構破壞平倉"
    if "WAIT_COOLDOWN" in r:
        return "A方案等待平倉冷卻", "平倉歸零後須滿指定 1M 收線根數才評估反向開倉"
    if "WAIT_BIAS_CONVERGE" in r:
        return "A方案等待乖離收斂", "1M 中軌乖離過大或仍在同向擴張，暫緩等待收斂後放行"
    if "BLOCK_5M_FILTER" in r:
        return "5M EMA7/10逆風禁開", "counter_5m_mode=BLOCK 下逆 5M 或雙線貼近走平鈍化禁止開倉"
    if "REDUCE_5M_COUNTER" in r:
        return "5M逆風/鈍化減碼放行", "以保守倉位(0.4x)放行，避免 V 轉初期卡死不開倉"
    if "PASS_5M_ALIGNED" in r:
        return "A方案順5M標準倉放行", "5M EMA7/10 順向排列，以 100% 標準倉位放行"
    if "PASS_FLAT_ENTRY" in r:
        return "空手常規開倉放行", "FLAT 狀態通過既有常規結構與 5M 權重審查"
    if "INVALID_TIMEOUT" in r:
        return "A方案逾時作廢", "超過最大等待 3M K 棒數，清除待觀察反向意圖退回 FLAT"
    if "INVALID_STRUCTURE" in r:
        return "A方案結構失效作廢", "3M 快線重新穿回原方向，清除待觀察反向意圖退回 FLAT"
    if "PENDING_REV_WAIT_CLOSE_COMPLETE" in r:
        return "A方案等待原倉平倉完成", "原倉位尚在平倉中（exit_in_flight），禁止提前誤開反向倉"
    if "PENDING_REV_WAIT_COOLDOWN" in r:
        return "A方案等待平倉冷卻", "轉向平倉後至少間隔 1 根完整收線才評估反向開倉，防同根劇烈波動反覆進出"
    if "PENDING_REV_WAIT_DEVIATION_CONVERGE" in r:
        return "A方案等待乖離收斂", "待觀察反向意圖仍處於 1M 中軌乖離過大或擴張中，暫緩等待收斂後放行"
    if "PENDING_REV_EXPIRED" in r:
        return "A方案反向意圖逾時作廢", "超過最大等待 K 棒數仍未滿足進場條件，自動清除待觀察反向意圖"
    if "PENDING_REV_STRUCTURE_INVALIDATED" in r:
        return "A方案結構失效作廢", "3M EMA3 重新穿回原方向使轉向結構失效，自動清除待觀察反向意圖"
    if "PENDING_REV_PASS_WITH_5M" in r:
        return "A方案順5M標準倉放行", "通過冷卻與乖離收斂確認且順 5M 方向，以標準倉位(1.0x)放行反向開倉"
    if "PENDING_REV_PASS_COUNTER_5M_REDUCED" in r:
        return "A方案逆5M減碼放行", "通過冷卻與乖離收斂確認但逆 5M 方向，以保守減碼倉位(0.5x)放行反向開倉"
    if "EXIT_3M_EMA3_KC_MID_REVERSAL" in r:
        return "A方案3M EMA3穿中軌轉向平倉", "3M EMA3 反向穿越 3M KC 中軌，先平倉並登記待觀察反向意圖（不直接反手）"
    if "BLOCK_5M_EMA10_FLAT_DEADZONE" in r:
        return "5M EMA10橫盤死區禁開", "5M EMA10 斜率處於死區（橫盤走平），無持倉不新開倉"
    if "BLOCK_LONG_5M_EMA10_ABOVE_MID" in r:
        return "5M EMA10在中軌上方禁多", "5M EMA10 位於通道中軌上方且未有效站穩突破，作法B預設不開多單"
    if "EXIT_PLAN_B_BREAKEVEN_GUARD" in r:
        return "作法B浮盈保本防線平倉", "浮盈曾達 +6.0% 後回抽觸及 +1.0% 保本底線，優先平倉防轉虧"
    if "EXIT_5M_EMA10_DIRECTION_REVERSED" in r:
        return "5M EMA10明確改方向平倉", "5M EMA10 確認翻轉改方向，執行趨勢出場"
    if "BLOCK_CHASE_KC_EDGE" in r:
        return "衝出KC通道外軌(>=105%)禁追", "現價衝出 1M KC 外軌超過 105% 通道半寬，避免追在極端末端"
    if "BLOCK_WAIT_PULLBACK_CONFIRM" in r:
        return "急回測待轉折確認", "急跌/急漲回測中軌期間，等待轉折確認 K 棒（TTL 4 根）"
    if "EXIT_3M_EMA3_CONVERGENCE_DEFENSE" in r:
        return "3M EMA3收斂提前防守平倉", "未達明顯浮盈(<3%)且 3M EMA3 向中軌收斂縮回<=15%半寬或穿過中軌，提前平倉防守"
    if "BLOCK_3M_EMA3_TOO_CLOSE_TO_MID" in r:
        return "3M EMA3貼近中軌禁開", "3M EMA3 距 3M KC 中軌小於 25% 通道半寬，均線黏著洗盤禁止開倉"
    if "BLOCK_3M_EMA3_NOT_EXPANDING" in r:
        return "3M EMA3未往外擴張禁開", "3M EMA3 未在順勢側持續遠離 3M KC 中軌（動能收斂/回測），禁止開倉"
    if "BLOCK_LONG_3M_KC_DOWN" in r:
        return "3M KC中軌向下禁多", "大週期 3M KC 中軌明確向下，嚴格攔截逆勢做多訊號"
    if "BLOCK_SHORT_3M_KC_UP" in r:
        return "3M KC中軌向上禁空", "大週期 3M KC 中軌明確向上，嚴格攔截逆勢做空訊號"
    if "BLOCK_NARROW_KC_WIDTH" in r:
        return "KC通道過窄(死魚盤)禁開", "1M KC 通道寬度 (Upper-Lower)/Mid < 0.6%，屬窄幅箱體震盪禁止開倉"
    if "BLOCKED_TOO_CLOSE_TO_UPPER_KC" in r:
        return "貼近1M上軌(>=60%半寬)禁追多", "現價偏離 1M KC 中軌超過 60% 半寬，剩餘上漲空間不足禁止追多"
    if "BLOCKED_TOO_CLOSE_TO_LOWER_KC" in r:
        return "貼近1M下軌(>=60%半寬)禁追空", "現價偏離 1M KC 中軌超過 60% 半寬，剩餘下跌空間不足禁止追空"
    if "BLOCKED_UPPER_WICK_REJECTION_LONG" in r:
        return "長上影線遇阻禁追多", "前1~2根出現 >=1.2 ATR 長上影線且未突破高點，上方賣壓沉重禁止追多"
    if "BLOCKED_LOWER_WICK_REJECTION_SHORT" in r:
        return "長下影線承接禁追空", "前1~2根出現 >=1.2 ATR 長下影線且未跌破低點，下方買盤承接禁止追空"
    if "EXIT_TRAILING_PROFIT_LOCK" in r:
        return "平滑階梯移動鎖利平倉", "盤中淨ROI觸及只升不降移動鎖利線，最高優先級市價全平鎖利"
    if "BLOCKED_SLOW_EMA10_RESISTANCE_OR_MISMATCH_LONG" in r:
        return "5M EMA10壓制或雙線未共鳴禁多", "未達 5M EMA10 模式A/B放行條件或雙線魚尾過遠，禁止開多"
    if "BLOCKED_SLOW_EMA10_SUPPORT_OR_MISMATCH_SHORT" in r:
        return "5M EMA10托底或雙線未共鳴禁空", "未達 5M EMA10 模式A/B放行條件或雙線魚尾過遠，禁止開空"
    if "BLOCKED_DUAL_EMA_TREND_MISMATCH" in r:
        return "雙線(5M10+3M3)趨勢未共鳴禁開", "5M EMA10 與 3M EMA3 未同步多空排列或價格未同側共鳴，禁止開倉"
    if "EXIT_5M_EMA10_STRUCTURE_BREAK" in r or "EXIT_5M_EMA5_STRUCTURE_BREAK" in r:
        return "5M EMA10深層護城河破位平倉", "低浮盈階段價格實質突破 5M EMA10 深層護城河且斜率反轉，執行結構平倉"
    if "EXIT_PROFIT_3M_EMA3_TURN" in r:
        return "高浮盈3M EMA3轉折鎖利平倉", "曾達 +5% 以上浮盈後，3M EMA3 拐頭穿破（或破 5M EMA10），第一時間鎖利逃頂/抄底"
    if "HOLD_5M_EMA10_DEEP_MOAT_INTACT" in r or "HOLD_5M_EMA5_DEEP_MOAT_INTACT" in r:
        return "5M EMA10深層護城河保護續抱", "低浮盈階段 5M EMA10 趨勢護城河仍完好，忽略 1M 短線洗盤繼續抱單"
    if "EXIT_INTRABAR_WATERFALL" in r:
        return "盤中反向大瀑布即時平倉", "盤中單根>=1.5 ATR(或0.9%)或雙根>=2.0 ATR反向瀑布，最高優先級市價平倉"
    if "EXIT_HARD_SL_ROE_8PCT" in r:
        return "硬止損(-8%ROE)強制平倉", "即時未實現報酬率 <= -8.0%，無條件市價止損保護本金"
    if "EXIT_3M_EMA3_STRUCTURE_REVERSAL" in r:
        return "3M EMA3結構反轉平倉", "價格實際觸及/突破 3M EMA3 護城河且斜率反轉，執行結構平倉"
    if "BLOCKED_OVEREXTENDED_FROM_MID" in r:
        return "距1M中軌乖離過大禁追單", "現價距 1M KC 中軌超過 1.8 倍 1M ATR，避免追在瀑布末端"
    if "BLOCKED_EMERGENCY_SL_COOLDOWN_10M" in r:
        return "緊急止損後10m同向冷卻", "大瀑布或 -8% 止損後強制同向冷卻 10 分鐘（或待價格回測 1M 中軌解除）"
    if "EXIT_STRUCTURE_INVALIDATED" in r:
        return "波段結構點失效平倉", "1M/3M收盤價跌破起漲低點-0.5×3M_ATR（多）或漲破起跌高點+0.5×3M_ATR（空），結構失效平倉"
    if "EXIT_BREAKEVEN_GUARD_1_5PCT" in r:
        return "浮盈5%保本防線平倉", "曾達 +5.0% 以上浮盈後回落至 +1.5% 以下，立即市價保本平倉"
    if "EXIT_1M_EXTREME_ENGULF" in r:
        return "1M極端長K吞噬平倉", "單根1M反向實體 >1.8 ATR 且收盤穿過 3M EMA3，免等3M收線緊急平倉"
    if "BLOCKED_SAME_SIDE_3M_COOLDOWN" in r:
        return "同向3M追單冷卻禁開", "同向平倉後須完整走完至少1根3M K棒並站穩1M中軌且3M EMA3過死區才可再追"
    if "BLOCKED_SHORT_NOT_PEAK_TURNED_DOWN" in r:
        return "未完成峰頂轉下禁空", "1M KC 中軌尚未完成峰頂轉下或當根仍創近期新高，禁止逆勢開空"
    if "BLOCKED_LONG_NOT_TROUGH_TURNED_UP" in r:
        return "未完成谷底轉上禁多", "1M KC 中軌尚未完成谷底轉上或當根仍創近期新低，禁止逆勢開多"
    if "ENTRY_FAKEOUT_REVERSAL_ENGULF" in r:
        return "假突破反轉吞沒開倉", "誘多/誘空刺穿中軌失敗後，下一根反轉吞沒收線確認順勢開倉"
    if "EXIT_SHORT_INITIAL_ABNORMAL_SPIKE" in r:
        return "初期極端暴拉緊急平空", "初期階段單根陽線實體 >2.5 ATR 強勢站上 1M 中軌，緊急止損逃生"
    if "EXIT_LONG_INITIAL_ABNORMAL_DUMP" in r:
        return "初期極端暴殺緊急平多", "初期階段單根陰線實體 >2.5 ATR 強勢跌破 1M 中軌，緊急止損逃生"
    if "EXIT_SHORT_INITIAL_STRUCTURE_AND_EMA3_REVERSED" in r:
        return "初期雙線破位且EMA3轉多平空", "初期防洗盤期連2根站上 1M 中軌與 3M EMA3 且 3M EMA3 嚴格上彎，確認轉多平空"
    if "EXIT_LONG_INITIAL_STRUCTURE_AND_EMA3_REVERSED" in r:
        return "初期雙線破位且EMA3轉空平多", "初期防洗盤期連2根跌破 1M 中軌與 3M EMA3 且 3M EMA3 嚴格下彎，確認轉空平多"
    if "EXIT_SHORT_INITIAL_STRUCTURE_BROKEN" in r:
        return "初期1M中軌結構轉多平空", "初期防洗盤期連2根站上 1M 中軌或單根站上且中軌翻揚，確認轉多平空"
    if "EXIT_LONG_INITIAL_STRUCTURE_BROKEN" in r:
        return "初期1M中軌結構轉空平多", "初期防洗盤期連2根跌破 1M 中軌或單根跌破且中軌下彎，確認轉空平多"
    if "ENTRY_CROSS_3M_EMA3_KC_MID" in r:
        return "3M_EMA3×1M中軌交叉共振開倉", "已收線 3M EMA3 穿越 1M KC 中軌，經 P_cross 與異常K棒護欄校驗放行"
    if "BLOCKED_CROSS_SIGNAL_EXPIRED" in r:
        return "交叉訊號超時失效", "交叉發生超過 2 根已收線 K 棒時效窗口，放棄追價"
    if "BLOCKED_CROSS_FOLLOWUP_PRICE_DRIFT" in r:
        return "補票偏離過大禁開", "第 1~2 根補票價偏離交叉確認收盤價超過 1.5 倍 1M ATR，禁止追價"
    if "BLOCKED_CROSS_ESTIMATE_OUT_OF_RANGE" in r:
        return "預估交叉價越界禁開", "理論交叉價 P_cross 偏離超過 2.5 倍 ATR 或超出 1M KC 外軌，拒絕開倉"
    if "BLOCKED_ABNORMAL_CANDLE_RANGE" in r:
        return "異常長K棒振幅禁開", "觸發 K 棒全振幅超過 2.5 倍 1M ATR，防暴拉暴殺追價"
    if "BLOCKED_LONG_OVEREXTENDED_NEAR_UPPER_KC" in r:
        return "貼近/衝破上軌禁追多", "收盤已衝破 1M KC 上軌或超過半寬 80%，禁止追多"
    if "BLOCKED_SHORT_OVEREXTENDED_NEAR_LOWER_KC" in r:
        return "貼近/跌破下軌禁追空", "收盤已跌破 1M KC 下軌或超過半寬 80%，禁止追空"
    if "EXIT_LONG_PRE_CROSS_EMA3_TURN" in r:
        return "死叉前EMA3拐頭平多", "3M EMA3 走平/下彎且收線跌破，於兩線死叉前領先平多"
    if "EXIT_SHORT_PRE_CROSS_EMA3_TURN" in r:
        return "金叉前EMA3拐頭平空", "3M EMA3 走平/上彎且收線站上，於兩線金叉前領先平空"
    if "EXIT_LONG_PRE_CROSS_CONVERGENCE" in r:
        return "雙線急速收斂平多", "3M EMA3 與 1M KC 中軌間距收斂至 <=30% 最大開口，死叉前夕提前平多"
    if "EXIT_SHORT_PRE_CROSS_CONVERGENCE" in r:
        return "雙線急速收斂平空", "3M EMA3 與 1M KC 中軌間距收斂至 <=30% 最大開口，金叉前夕提前平空"
    if "BLOCKED_LONG_MIDLINE_NOT_RISING" in r:
        return "1M中軌未向上禁多", "1M KC 中軌走平或下彎，防搶跑禁止開多"
    if "BLOCKED_SHORT_MIDLINE_NOT_FALLING" in r:
        return "1M中軌未向下禁空", "1M KC 中軌走平或上彎，防搶跑禁止開空"
    if "BLOCKED_LONG_BEARISH_CANDLE" in r:
        return "陰線收線禁多", "禁止在陰線收線當下直接開多"
    if "BLOCKED_SHORT_BULLISH_CANDLE" in r:
        return "陽線收線禁空", "禁止在陽線收線當下直接開空"
    if "BLOCKED_POST_EXIT_KNIFE_CATCH" in r:
        return "平倉後回檔防接刀", "同向平倉後價格仍創回檔新低/反彈新高，禁止中途接刀開倉"
    if "BLOCKED_SWING_EXTREME_RETRACE" in r:
        return "波段極值回落冷卻", "觸及外軌平倉後未破前高/前低且未連2根收穩同側，禁止二次開倉"
    if "BLOCK_MA_RIBBON_TANGLED" in r:
        return "1M均線糾結走平禁開", "1M 快慢均線粘合糾結或慢線走平，未拉開有效多空排列禁止開倉"
    if "BLOCK_KC_BANDS_FLAT" in r:
        return "KC上下軌平行收口禁開", "1M KC 上下軌水平走平或通道持續收窄，判定為死魚箱體禁止開倉"
    if "BLOCK_5M_EMA5_FLAT" in r:
        return "5M EMA5走平鈍化禁開", "大週期 5M EMA5 斜率走平或反向，禁止逆勢或橫盤偷跑開倉"
    if "BLOCKED_TREND_MISMATCH" in r:
        return "雙中軌趨勢未同步禁開", "1M KC 中軌與 3M KC 中軌未同步同向，禁止開倉"
    if "BLOCKED_PRICE_STRUCTURE" in r:
        return "收盤未守住結構線禁開", "收盤價未同時位於 1M KC 中軌與 3M EMA3 同側，禁止開倉"
    if "BLOCKED_REVERSAL_WICK" in r:
        return "超長反轉影線禁開", "出現超過實體 1.5 倍的反向長影線，防追高殺低禁止開倉"
    if "BLOCKED_FEE_BUFFER" in r:
        return "通道空間不足手續費禁開", "距目標通道邊緣空間不足雙邊手續費覆蓋，暫緩開倉"
    if "EXIT_1M_TREND_REVERSAL" in r:
        return "1M趨勢結構反轉平倉", "連2根收破1M KC中軌(且EMA5在反側)或反色實體破1M中軌與EMA5且浮盈<=+0.5%，解除大週期保護立即平倉"
    if "EXIT_3M_EMA3_REVERSAL" in r:
        return "3M EMA3反轉破線平倉", "深粉紅線 3M EMA3 拐頭反轉且 K 棒收破，順勢平倉離場"
    if "BLOCK_3M_EMA3_BEARISH_PRESSURE" in r:
        return "3M_EMA3仍向下壓制禁多", "已收線 3M EMA3 仍向下壓制，禁止逆勢開多"
    if "BLOCK_3M_EMA3_BULLISH_SUPPORT" in r:
        return "3M_EMA3仍向上支撐禁空", "已收線 3M EMA3 仍向上支撐，禁止逆勢開空"
    if "WAIT_POSITION_OP" in r:
        return "持倉監控中", "目前已有持倉，由 3M/5M 結構破壞監控中 ＋ 移動鎖利即時保護"
    if "EXIT_7TIER_LOCK_T" in r:
        return "7階無條件直通鎖利平倉", "淨 ROI 跌破前後端共用鎖利底線 current_lock_floor_roi，無視 5M 均線直接市價全平"
    if "EXIT_1M_MID_CROSS" in r:
        return "破1M中軌交叉平倉", "已收線 1M 有效跌破/站上 1M KC 中軌緩衝且 MA1/MA3 交叉或中軌轉向，立即市價全平"
    if "BLOCK_DEAD_FISH_NARROW_CHANNEL" in r:
        return "死魚窄通道禁開", "1M KC 通道總寬度未達雙邊手續費 3.5 倍，禁止在死魚盤開倉"
    if "BLOCK_CONTRACTING_EXTREME_DEVIATION" in r:
        return "縮口極端乖離防追價", "1M KC 通道縮口且價格衝出外軌超過 0.8 倍通道寬度，禁止接刀"
    if "BLOCK_WHIPSAW_COOLDOWN_4BARS" in r:
        return "震盪雙巴冷卻4根", "反手單 2 根內再觸發結構破位，強制雙向冷卻 4 根 1M K 棒"
    if "BLOCK_OPEN_COUNT_15M_LIMIT" in r:
        return "15m一般開倉達上限", "15 分鐘內一般開倉已達 2 次上限（鎖利接回與破軌反手不計入）"
    if "EXIT_1M_MID_CONFIRMED_2BAR" in r:
        return "連2根破1M中軌確認平倉", "防單根假反彈確認完成：連續 2 根已收線 1M K 棒站穩 1M KC 中軌反側，執行平倉"
    if "HOLD_1M_MID_SINGLE_BAR_WAIT" in r:
        return "單根穿1M中軌防洗盤續抱", "5M EMA 中軌仍順勢，單根反向 K 棒剛穿 1M 中軌不急平，等下一根收線確認"
    if "EXIT_PEAK_INTRABAR_TRAIL" in r:
        return "峰谷盤中回吐40%鎖利", "達 1.5×1M_ATR 或 +2.5% 淨浮盈後，盤中自峰值回吐超過 40% 免等收線立即市價鎖利"
    if "EXIT_PEAK_EMA5_REVERSAL" in r:
        return "峰谷收破1M_EMA5鎖利", "達 1.2×1M_ATR 或 +2.0% 淨浮盈且滿 2 根，反色收破 1M EMA5 且 EMA5 轉平/拐頭立即鎖利平倉"
    if "EXIT_PROFIT_GIVEBACK_1M_MID" in r:
        return "高檔回吐破1M中軌保本", "曾達 +2.0% 淨浮盈後回吐至 +0.3% 以下且破 1M KC 中軌，立即保本平倉"
    if "BLOCK_CHANNEL_B_AT_EXTREME_BAND" in r:
        return "通道B外軌極端禁追價", "已收線收盤價衝出同側 1M KC 外軌超過 0.35 ATR，禁止在天花板追多／地板追空"
    if "BLOCK_RATE_LIMIT_MAX_TRADES" in r:
        return "開倉頻率達上限禁開", "滑動時間窗開倉次數已達上限（30m最多2筆／60m最多3筆），強制空手觀望"
    if "COOLDOWN_POST_EXIT_3M" in r:
        return "平倉後3m強制冷卻", "無論盈虧平倉後強制冷卻 3 分鐘（180 秒），禁止提前解鎖"
    if "COOLDOWN_CONSECUTIVE_LOSS_10M" in r:
        return "連虧10m強制冷卻", "連續 2 筆虧損強制進入 10 分鐘（600 秒）冷卻，禁止提前解鎖"
    if "COOLDOWN_AFTER_LOSS" in r:
        return "單筆虧損90s短冷卻", "剛發生虧損平倉，強制進入 90 秒短冷卻（反向突破棕色線可提前解鎖）"
    if "COOLDOWN_CONSECUTIVE_LOSS" in r:
        return "連虧冷卻保護(4m)", "連續 2 筆虧損或 4 分鐘內多空雙巴，進入 4 分鐘冷卻（反向突破棕色線可提前解鎖）"
    if "BLOCK_EMA5_IN_KC_CENTER_8PCT" in r or "BLOCK_EMA5_IN_KC_CENTER_3PCT" in r or "BLOCK_EMA5_IN_KC_CENTER_5PCT" in r:
        return "EMA5貼中軌±8%盤整禁開", "1M EMA5 位於 1M KC 中軌 ±8% 窄幅盤整區，暫緩開倉"
    if "BLOCKED_HTF_STRONG_OPPOSING" in r:
        return "大週期強勢逆向禁開", "大週期棕色線仍強勢逆向且斜率未收斂，禁止逆勢開倉"
    if "BLOCKED_COOLDOWN_UNTIL_TS" in r:
        return "冷卻時間未到暫緩反手", "大週期線突破平倉後時間戳冷卻未到期，到期自動解鎖"
    if "EMERGENCY_HTF_LINE_BREAK" in r:
        return "大週期線突破平倉", "盤整期收盤有效突破大週期結構線（棕色線 ±Buffer），確認結構破壞平倉"
    if "EMERGENCY_HTF_SLOPE_STALL_EXIT" in r:
        return "橫盤超時斜率走平平倉", "窄幅盤整超過 8 根 K 線且大週期結構線斜率鈍化/反勾，提前平倉"
    if "EMERGENCY_HTF_SPIKE_EXIT" in r:
        return "大週期插針即時平倉", "盤中劇烈反向貫穿大週期結構線超過插針閾值，免等收線立即市價平倉"
    if "HOLD_CONSOLIDATION_HTF_PROTECTED" in r:
        return "盤整期大週期線保護抱單", "EMA5 位於 1M KC ±8% 盤整區且仍受大週期結構線保護，過濾 1M 中軌洗盤"
    if "BLOCK_EMA5_FLAT" in r:
        return "EMA5走平無動能禁開", "1M EMA5 單根變化小於 KC 寬度 0.8%（走平無動能），暫緩開倉（不冷卻、突破即解鎖）"
    if "BLOCK_EMA5_IN_KC_CENTER" in r:
        return "EMA5貼中軌盤整禁開", "1M EMA5 位於 KC 正中央 ±8% 盤整區或極窄死魚盤，暫緩開倉（不冷卻）"
    if "BLOCK_DATA_NOT_READY" in r:
        return "暖機資料未就緒", "1M/3M 有效 K 線不足 30 根或指標為空，暫緩開倉"
    if "BLOCKED_LOBSTER_ENTRY_DATA_STALE" in r:
        return "行情資料過期", "1M/3M/5M 最新已收線資料未與即時報價時間對齊，禁止使用過期訊號"
    if "NARROW_KC_RANGE" in r:
        return "KC通道過窄", "5M 或 1M KC 寬度低於 0.15%，視為橫盤而暫停開倉"
    if "OVEREXTENDED_FROM_1M_MID" in r:
        return "1M中軌乖離過大", "報價已超出同側 1M KC 外軌 0.5 ATR 以上，禁止追價"
    if "WAIT_5M_EMA7_TREND_OR_SLOPE" in r:
        return "5M EMA7趨勢未達標", "5M 收盤位置或 EMA7 百分比斜率未達 0.05% 門檻"
    if "WAIT_3M_1M_KC_MIDLINE_ALIGNMENT" in r:
        return "3M/1M中軌未共振", "3M 與 1M 已收線 KC 中軌必須有明確且同向的斜率"
    if "BLOCKED_LOBSTER_5M_ENTRY_ALREADY_FILLED" in r:
        return "同根5M已開過倉", "本根 5M K 線已有成功開倉紀錄，等待下一根 5M"
    if "LOBSTER_POST_EXIT_COOLDOWN" in r or "LOBSTER_POST_EXIT" in r:
        return "平倉後冷卻中", "等待平倉後新的已收線 1M K 訊號，避免即時反手"
    if "PRIORITY_EXIT_P0_PROFIT_LOCK" in r or "STAGED_PROFIT_LOCK" in r:
        return "階梯鎖利平倉", "浮盈跌破階梯保底鎖利線，P0最高優先級立即市價平倉鎖利"
    if "BLOCKED_SAME_CANDLE_ANTI_CHOP" in r:
        return "同K棒防刷單", "同一根 1m K 棒平倉後防反覆秒開刷單保護"
    if "BLOCKED_REQUIRES_NEW_LOW_BELOW_LAST_EXIT" in r:
        return "等跌破前平倉價", "空單平倉後價格須實質跌破上次平倉點才准續追，防止原地追空"
    if "BLOCKED_REQUIRES_NEW_HIGH_ABOVE_LAST_EXIT" in r:
        return "等突破前平倉價", "多單平倉後價格須實質突破上次平倉點才准續追，防止原地追多"
    if "5U_DYNAMIC_TRAILING_LOCK" in r:
        return "5U動態鎖利", "浮盈曾達 5U 以上，動態回撤 25% 立即市價平倉獲利落袋"
    if "BLOCKED_LONG_ON_BEARISH_TREND" in r:
        return "空頭趨勢禁開多", "市場主趨勢為空頭 (KC向下/均線空頭排列)，順勢鐵律100%一票否決開多"
    if "BLOCKED_SHORT_ON_BULLISH_TREND" in r:
        return "多頭趨勢禁開空", "市場主趨勢為多頭 (KC向上/均線多頭排列)，順勢鐵律100%一票否決開空"
    if "WAIT_NEW_KC_BREAKOUT" in r:
        return "等待有效破軌", "尚未形成有效破軌或兩根實體確認 (WAIT_NEW_KC_BREAKOUT)"
    if "BLOCKED_MA5_MA15_CROSS_CHOP" in r:
        return "均線糾纏震盪", "近6根K棒均線頻繁交錯糾纏 (Chop Filter)，死水震盪一票否決"
    if "KC_TREND_NOT_UP" in r:
        return "KC中軌非向上", "KC通道中軌未向上發散，禁止開多"
    if "KC_TREND_NOT_DOWN" in r:
        return "KC中軌非向下", "KC通道中軌未向下發散，禁止開空"
    if "MA5_SLOPE_FLAT_FOR_LONG" in r:
        return "MA5走平未上翹", "MA5斜率走平未明顯向上發散，禁止開多"
    if "MA5_HOOKING_DOWN" in r or "MA5_FLAT_OPPOSITE" in r or "BLOCKED_BY_MA5_DOWNWARD" in r:
        return "MA5下彎熄火", "MA5即時斜率走平或向下彎折，動能熄火嚴禁開多"
    if "MA5_HOOKING_UP" in r or "BLOCKED_BY_MA5_UPWARD" in r:
        return "MA5上勾衰退", "MA5即時斜率走平或向上勾頭，空頭動能衰退嚴禁開空"
    if "CANNOT_LONG_WHEN_KC_DOWN" in r:
        return "KC通道向下禁多", "KC通道中軌下行，空頭走勢嚴禁開多"
    if "CANNOT_SHORT_WHEN_KC_UP" in r:
        return "KC通道向上禁空", "KC通道中軌上行，多頭走勢嚴禁開空"
    if "NO_GOLDEN_CROSS" in r or "NO_VALID_GOLDEN_CROSS" in r:
        return "未成實質金叉", "最近K棒未發生MA5向上實質穿越MA15"
    if "NO_DEATH_CROSS" in r or "NO_VALID_DEATH_CROSS" in r:
        return "未成實質死叉", "最近K棒未發生MA5向下實質貫穿MA15"
    if "TOO_CLOSE_TO_UPPER" in r or "LONG_TOO_CLOSE_TO_UPPER_RAIL" in r:
        return "貼近上軌空間不足", "距KC上軌不足20%空間，貼軌追多獲利空間狹小"
    if "TOO_CLOSE_TO_LOWER" in r or "SHORT_TOO_CLOSE_TO_LOWER_RAIL" in r:
        return "貼近下軌空間不足", "距KC下軌不足20%空間，貼軌追空獲利空間狹小"
    if "CHOP_BANDWIDTH_TOO_NARROW" in r:
        return "通道帶寬過窄", "KC通道帶寬 < 1.2%，市場處於死水窄幅震盪"
    if "VETO: ABSOLUTE_BANDWIDTH_TOO_FLAT" in r or "EXTREME_VOLATILITY_COMPRESSION" in r:
        return "波幅極度壓縮", "通道帶寬極度扁平或壓縮，缺乏波動度一票否決"
    if "ROOF_CHASE" in r or "MACRO_CANDLE_STRUCTURE_ROOF_CHASE" in r:
        return "天花板追多攔截", "全視角K線審查：價格處於結構天花板高位，防追高一票否決"
    if "FLOOR_CHASE" in r or "MACRO_CANDLE_STRUCTURE_FLOOR_CHASE" in r:
        return "地板追空攔截", "全視角K線審查：價格處於結構地板低位，防追低一票否決"
    if "EXHAUSTION_WICK" in r or "LATE_CHASE_LONG_EXHAUSTION_WICK" in r or "LATE_CHASE_SHORT_EXHAUSTION_WICK" in r:
        return "長影線衰竭防追", "長影線佔比過高且大於實體，動能進入強弩之末防追單一票否決"
    if "STALE_BARS" in r or "STALE_CONTINUATION" in r:
        return "軌外過久防追", "同側軌外連續收線過久，動能衰減防追單一票否決"
    if "LATE_CHASE_LONG_BIAS" in r or "LATE_CHASE_SHORT_BIAS" in r or "BAND_EXTENSION" in r or "MA5_DISTANCE" in r:
        return "乖離過大防追", "價格偏離均線或軌道過遠，防暴拉/暴跌末端追單一票否決"
    if "VETO_HOLDING_UNTIL_TRUE_PIVOT" in r:
        return "未達真峰谷抱牢", "尚未形成並收線確認三點真峰谷樞紐，持倉防洗一票否決平倉"
    if "VETO_HOLDING_HEALTHY_PULLBACK" in r:
        return "健康回踩防洗", "價格仍守在關鍵均線之上/下，持倉防洗一票否決平倉"
    if "BLOCKED_MAX_SLOTS" in r:
        return "槽位已滿", "已達到系統最大持倉槽位限制 (MAX_SLOTS)"
    if "BLOCKED_INSUFFICIENT_MARGIN" in r:
        return "保證金不足", "錢包可用保證金不足以支付最低下單名義價值"
    if "BLOCKED_DAILY_LOSS" in r:
        return "每日虧損保護", "已達到當日虧損保護上限，自動熔斷"
    if "already filled" in r or "重複開倉" in r:
        return "重複開倉攔截", "該確認棒已有部位或委託，避免重複下單"
    if "COOLDOWN_ACTIVE" in r:
        return "震盪連虧冷卻", "15根K線內連虧2筆進入防洗盤冷卻期，暫停開倉5根K線"
    if "BLOCKED_WEAK_BODY" in r or "WEAK_BODY" in r:
        return "K線實體過弱", "當前K線實體未達0.35 ATR或未拉開與中軌距離，排除小碎步盤整"
    if "BLOCKED_MA_TANGLE" in r or "MA_TANGLE" in r:
        return "均線糾纏纏繞", "MA5與MA15未發散拉開，均線糾結橫盤防呆攔截"
    if "OPPOSITE_CLOSED_BODY" in r:
        return "收線方向不符", "前一根已收線方向不符；即時破軌尚未收線確認"
    
    clean_r = r.replace("BLOCKED_", "").replace("REJECT_ENTRY: ", "").replace("VETO: ", "").replace("🛑 [ENTRY_GATE_FAIL] ", "")
    short_r = clean_r[:16]
    return short_r, r

def map_block_reason(reason, close=None, last=None):
    if not reason or reason == "NONE": return "NONE"
    short_text, full_detail = parse_intercept_info(reason)
    if short_text:
        return short_text
    
    if "REJECT_ENTRY" in reason and "門禁一未過" in reason and "< 0.5 ATR" in reason:
        return "實體未達起爆要求 (< 0.5 ATR)"
    if "WAIT_POST_EXIT_5_BAR" in reason:
        return "冷卻中 (WAIT_POST_EXIT_5_BAR)"
    if reason == "BLOCKED_OPPOSITE_CLOSED_BODY":
        return "上一根已收線 K 棒方向不符；即時破軌尚未收線確認"
    if reason == "FILLED":
        return "已成功開倉"
    if reason.startswith("CLOSED_"):
        return "已收線訊號成立，尚無下單結果"
    if "CHANNEL_NOT_EXPANDING" in reason or "LOW_VOLATILITY" in reason or "RAIL_NOT" in reason:
        return "通道未連續張嘴或寬度不足"
    if "WAIT_NEW" in reason or "SMALL" in reason:
        return "等待實體放大 / 未達起爆形態"
    if "MA3" in reason or "DIVERGING" in reason:
        return "MA3/MA15 未順向排列或斜率不對"
    if reason.startswith(("BLOCKED_CK_", "WAIT_CK_", "CK_")):
        return "CK 狀態尚未連續同向"
    if "BTC" in reason or "DUMPING" in reason or "PUMPING" in reason:
        return "BTC 熔斷保護中"
    return reason

def latest_entry_diagnostic(cache, symbol, side):
    signal = cache.get((symbol, side, 'CLOSED_SIGNAL'))
    execution = cache.get((symbol, side, 'EXECUTION'))
    if execution and signal and execution[0] == signal[0]:
        if "REJECT" in str(execution[1]) or "BLOCKED" in str(execution[1]):
            return execution
        if str(signal[1]).startswith('CLOSED_') or "符合標準開倉範例" in str(signal[1]):
            return execution
    return signal


def get_chart_metrics():
    metrics = {}
    cache = getattr(engine, '_channel_exit_frames', {})
    for symbol in visible_symbols():
        frame = cache.get(symbol)
        if frame is not None and not frame.empty:
            last = frame.iloc[-1]
            close = float(last.get('close', 0))
            kc_upper = float(last.get('kc_upper', 0))
            kc_lower = float(last.get('kc_lower', 0))
            atr = float(last.get('atr', 0))
            
            if close > 0 and atr > 0:
                dist_to_upper = kc_upper - close
                dist_to_upper_pct = (dist_to_upper / close) * 100
                
                dist_to_lower = close - kc_lower
                dist_to_lower_pct = (dist_to_lower / close) * 100
                
                breakout_status = "INSIDE_CHANNEL"
                block_reason = "NONE"
                
                gate_cache = getattr(engine, "_entry_gate_diagnostics", {})
                if close > kc_upper:
                    breakout_status = "LONG_BROKEN"
                    reason_data = latest_entry_diagnostic(gate_cache, symbol, "LONG")
                    if reason_data:
                        block_reason = map_block_reason(reason_data[1], close, last)
                elif close < kc_lower:
                    breakout_status = "SHORT_BROKEN"
                    reason_data = latest_entry_diagnostic(gate_cache, symbol, "SHORT")
                    if reason_data:
                        block_reason = map_block_reason(reason_data[1], close, last)
                
                metrics[symbol] = {
                    "dist_to_upper": dist_to_upper,
                    "dist_to_upper_pct": dist_to_upper_pct,
                    "dist_to_lower": dist_to_lower,
                    "dist_to_lower_pct": dist_to_lower_pct,
                    "min_body_atr": 0.55 * atr,
                    "breakout_status": breakout_status,
                    "block_reason": block_reason,
                    "kc_width_atr": (kc_upper - kc_lower) / atr
                }
    return metrics

@app.get("/api/status")
async def get_status(response: Response):
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    }
    # 雙重備援防呆：若即時 Ticker 超過 5 秒未更新，優先以 120 秒內最新 1M K 線收盤價補齊，否則即時 fetch_ticker
    _now_ts = time.time()
    if _now_ts - float(getattr(engine, "last_ticker_success_ts", 0.0) or 0.0) > 5.0:
        for _sym in visible_symbols():
            _refreshed = False
            for _k_key, _k_entry in list(_kline_cache.items()):
                if not isinstance(_k_key, tuple) or len(_k_key) < 2:
                    continue
                if _k_key[0] == _sym and _k_key[1] == "1m":
                    _saved = float(_k_entry.get("saved_at") or 0.0)
                    _rows = (_k_entry.get("payload") or {}).get("data") or []
                    if _rows and (_now_ts - _saved) <= 120.0:
                        _px = float(_rows[-1].get("close") or 0.0)
                        if _px > 0:
                            engine.tickers[_sym] = _px
                            engine.last_ticker_success_ts = _now_ts
                            _refreshed = True
                            break
            if not _refreshed and getattr(engine, "exchange", None) is not None:
                try:
                    _tk = await asyncio.wait_for(engine.exchange.fetch_ticker(_sym), timeout=2.0)
                    _px = float((_tk or {}).get("last") or (_tk or {}).get("close") or 0.0)
                    if _px > 0:
                        engine.tickers[_sym] = _px
                        engine.last_ticker_success_ts = _now_ts
                except Exception:
                    pass
    await engine.account.update_positions(engine.tickers)
    unrealized = current_unrealized_pnl()
    active_pos_list = positions_with_triggers()
    hist_trades = all_historical_trades()
    tracker = _paper_account_tracker()
    account_balance = _account_balance_snapshot()
    balance_val = account_balance["balance"]
    available_bal = account_balance["available_balance"]
    realized_val = account_balance["realized_pnl"]

    payload = numpy_safe({
        "is_running": engine.is_running,
        "api_weight_1m": getattr(engine, 'api_weight_1m', 0),
        "entry_candle_exit_policy": "龙虾/USDT：新平倉判定只在新1M收線執行；1M KC中軌反向且反向長K達1.2 ATR立即平倉，否則觀察中/小反向K，並以已收線3M KC中軌作結構底線。收盤回到持倉安全側即解除觀察。5M EMA解鎖及舊平倉確認鎖已移除；Net ROE鎖利、帳戶硬止損與手動平倉保留。",
        "meme_top_pivot_short_policy": "龍蝦、CAP、1000PEPE新增單根已收線0.40前棒ATR頂部死叉空單：MA5下降、前棒MA5≥MA15且確認棒MA5<MA15，紅實體收盤低於MA15。妖幣頂部／底部轉折與MA交叉入口採放寬KC位置（SHORT>=0.25、LONG<=0.75），不要求先跌至上半通道／漲至下半通道；一般入口及非妖幣維持原KC位置門檻。KC明確逆向、大週期明確反向、1ATR MA15乖離、0.8ATR下軌延伸、震盪、冷卻及帳戶安全仍保留。原0.70ATR早期破位仍不要求下軌外；不保證特定時間成交。",
        "meme_bottom_v_long_policy": "龍蝦、CAP、1000PEPE新增TRIGGER_BOTTOM_V_REVERSAL_0903：已收線綠K實體至少0.50前棒ATR、MA5嚴格上升且由前棒MA5≤MA15轉為確認棒MA5>MA15，收盤與最新報價均在KC中軌及MA15之上。妖幣底部轉折與MA交叉採KC位置不高於0.75；一般入口及非妖幣維持原門檻。不得繞過逆KC、逆大週期、1ATR MA15乖離、非爆發多單0.5ATR上軌延伸、震盪、冷卻及帳戶安全；最終送單須保留原觸發型態。五根完整持倉及0.50ATR結構出口不變。",
        "meme_long_v2_policy": "龍蝦、CAP、1000PEPE做多新增TRIGGER_1145_EARLY_BREAKOUT：已收線綠K實體至少0.50前棒ATR、開盤不高於KC中軌或MA15、收盤與報價均高於兩線、MA5上升且高於MA15；可豁免1m KC滯後斜率，但大週期空頭仍禁止。TRIGGER_1148_SQUEEZE_BREAKOUT需收綠實體至少0.70前棒ATR、收盤在上軌外且MA5上升並高於MA15，收盤與最新報價取較極端者距上軌最多1.5前棒ATR；未另加量能或縮口判準。兩入口都保留1前棒ATR MA15乖離、8棒交叉震盪、兩根完整平倉後冷卻及帳戶安全。原0903金叉型態在KC非反向時保留優先，快取與送單必須重驗同一觸發；1145/1148不是指定時間或成交保證。空單、平倉與WAIT不變。",
        "meme_early_entry_policy": "龍蝦、CAP、1000PEPE新增MEME_GATE_ENTRY單根已收線1m入口：多單0.40前棒ATR早期起漲（MA5向上且可等於MA15，不要求新金叉）、0.8前棒ATR爆發、回踩中軌後MA5新金叉或MA15實體突破；空單維持0.7前棒ATR早期破位、MA5新死叉中軌／MA15或下軌跌破且MA15下降。早期起漲與大實體只要求收盤與報價在中軌／MA15新側，不要求開盤穿越；僅豁免縮口與走平，不豁免明確反向KC、大方向、乖離或震盪。所有自動入口包括外軌峰谷與重開都受大週期反向禁入、MA5斜率與MA15排列、1前棒ATR乖離、空單0.8ATR下軌延伸、8棒交叉至少3次禁入及成功平倉後兩根完整1m冷卻限制；0.8ATR爆發多單上軌延伸最多1.2ATR，0.40ATR早期起漲仍為0.5ATR。保留原兩根入口及帳戶安全，不保證特定分鐘成交。",
        "meme_holding_policy": "龙虾/USDT普通策略出场仅在新1分钟收线评估：1分钟KC中轨转向/收盘越轨触发观察，反向长K达到1.2 ATR立即平仓；中K连续2根、小K连续3根未转回或3分钟收盘突破KC中轨时平仓。回到1分钟KC安全侧立即解除观察。旧5分钟EMA解锁及平仓确认锁已停用；Net ROE、硬止损及手动平仓保留。",
        "strategy": "龙虾/USDT进场规则维持现行逻辑。持仓出场改由新1分钟收线、KC中轨与ATR分级观察及3分钟KC中轨底线管理；旧5分钟EMA解锁与旧平仓确认锁已移除。Net ROE鎖利、帳戶硬止損及手動平倉保留。",
        "lobster_entry_ema_period": LOBSTER_ENTRY_EMA_PERIOD,
        "min_ema7_slope_pct": MIN_EMA7_SLOPE_PCT,
        "min_kc_width_pct": MIN_CHANNEL_WIDTH_PCT,
        "max_1m_kc_extension_atr": LOBSTER_MAX_1M_KC_EXTENSION_ATR,
        "environment": effective_runtime_environment(),
        "paper_trading": PAPER_TRADING,
        "profit_lock_enabled": ENABLE_PROFIT_LOCK,
        "entry_submission_enabled": ENTRY_SUBMISSION_ENABLED,
        "wait_entry_enabled": bool(
            PAPER_TRADING
            and ENTRY_SUBMISSION_ENABLED
            and (TRADING_ENABLED or DRY_RUN)
            and isinstance(engine.account, PaperAccount)
            and getattr(engine, "wait_entry_authority", None) is not None
        ),
        "reset_account_supported": callable(getattr(engine.account, "reset_state", None)),
        "available_balance": available_bal,
        "step4_paper_balance": round(tracker.current_balance, 2),
        "step4_realized_pnl": round(tracker.total_realized_pnl, 4),
        "port": PORT,
        "balance": balance_val,
        "realized_pnl": realized_val,
        "unrealized_pnl": round(unrealized, 2),
        "estimated_net_unrealized_pnl": round(estimated_net_unrealized_pnl(), 2),
        "leverage": LEVERAGE,
        "leverage_map": {
            symbol: engine.symbol_rotation.get_dynamic_leverage(symbol, 100)
            for symbol in DEFAULT_SYMBOLS
        },
        "leverage_by_score": active_leverage_by_score(),
        "signal_leverage_caps": {
            str(score): ("symbol_max" if cap is None else cap)
            for score, cap in SIGNAL_LEVERAGE_CAPS
        },
        "max_slots": MAX_SLOTS,
        "effective_slots": get_effective_slot_count(engine.account.get_wallet_balance()),
        "trade_amount": round(configured_trade_amount(), 2),
        "pullback_outcome_stats": dict(engine.account.pullback_outcome_stats),
        "entry_filter_stats": dict(engine.account.entry_filter_stats),
        "entry_filter_last": dict(engine.account.entry_filter_last),
        "shadow_parameter_stats": dict(engine.account.shadow_parameter_stats),
        "shadow_parameter_last": dict(engine.account.shadow_parameter_last),
        "btc_lead_shadow": engine.btc_lead_shadow_status(),
        "taker_fee_rate": TAKER_FEE_RATE,
        "slippage_pct": SLIPPAGE_PCT,
        "symbols": visible_symbols(),
        "symbol_directions": {
            symbol: engine.symbol_rotation.direction_map.get(symbol, "WAIT")
            for symbol in DEFAULT_SYMBOLS
        },
        "market_modes": {
            symbol: engine._continuous_market_mode_for(
                symbol, "", engine.tickers.get(symbol, 0.0),
            )
            for symbol in visible_symbols()
        },
        "symbol_rotation": engine.symbol_rotation.status(),
        "market_surveillance": engine.market_surveillance_status(),
        "volatility_stats": {
            symbol: engine.symbol_rotation.volatility_stats[symbol]
            for symbol in DEFAULT_SYMBOLS
            if symbol in engine.symbol_rotation.volatility_stats
        },
        "trade_ai_analysis": engine.symbol_rotation.trade_analysis.status(),
        "trade_ai_worker": {
            "mode": "event_driven",
            "running": bool(
                engine.analysis_task and not engine.analysis_task.done()
            ),
            "retry_after_sec": engine.symbol_rotation.trade_analysis.retry_after_sec,
        },
        "tickers": visible_tickers(),
        "ticker_updated_at": engine.last_ticker_success_ts,
        "positions": positions_with_triggers(),
        "trades": hist_trades[:50],
        "total_trades": len(hist_trades),
        "trade_dates": sorted({trade_date_str(t) for t in hist_trades}, reverse=True),
        "logs": visible_system_logs(),
        "chart_metrics": get_chart_metrics()
    })
    return JSONResponse(content=payload, headers=headers)

@app.get("/api/prices")
async def get_prices(response: Response):
    """輕量即時價格端點 — 前端每秒輪詢，只更新 tickers 與 positions"""
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    }
    # 雙重備援防呆：若即時 Ticker 超過 5 秒未更新，優先以 120 秒內最新 1M K 線收盤價補齊，否則即時 fetch_ticker
    _now_ts = time.time()
    if _now_ts - float(getattr(engine, "last_ticker_success_ts", 0.0) or 0.0) > 5.0:
        for _sym in visible_symbols():
            _refreshed = False
            for _k_key, _k_entry in list(_kline_cache.items()):
                if not isinstance(_k_key, tuple) or len(_k_key) < 2:
                    continue
                if _k_key[0] == _sym and _k_key[1] == "1m":
                    _saved = float(_k_entry.get("saved_at") or 0.0)
                    _rows = (_k_entry.get("payload") or {}).get("data") or []
                    if _rows and (_now_ts - _saved) <= 120.0:
                        _px = float(_rows[-1].get("close") or 0.0)
                        if _px > 0:
                            engine.tickers[_sym] = _px
                            engine.last_ticker_success_ts = _now_ts
                            _refreshed = True
                            break
            if not _refreshed and getattr(engine, "exchange", None) is not None:
                try:
                    _tk = await asyncio.wait_for(engine.exchange.fetch_ticker(_sym), timeout=2.0)
                    _px = float((_tk or {}).get("last") or (_tk or {}).get("close") or 0.0)
                    if _px > 0:
                        engine.tickers[_sym] = _px
                        engine.last_ticker_success_ts = _now_ts
                except Exception:
                    pass
    await engine.account.update_positions(engine.tickers)
    unrealized = current_unrealized_pnl()
    tracker = _paper_account_tracker()
    account_balance = _account_balance_snapshot()
    payload = numpy_safe({
        "symbols": visible_symbols(),
        "symbol_directions": {
            symbol: engine.symbol_rotation.direction_map.get(symbol, "WAIT")
            for symbol in DEFAULT_SYMBOLS
        },
        "market_modes": {
            symbol: engine._continuous_market_mode.get(symbol, "WAIT")
            for symbol in visible_symbols()
        },
        "tickers": visible_tickers(),
        "ticker_updated_at": engine.last_ticker_success_ts,
        "positions": positions_with_triggers(),
        "unrealized_pnl": round(unrealized, 2),
        "estimated_net_unrealized_pnl": round(estimated_net_unrealized_pnl(), 2),
        "realized_pnl": account_balance["realized_pnl"],
        "balance": account_balance["balance"],
        "available_balance": account_balance["available_balance"],
        "step4_paper_balance": round(tracker.current_balance, 2),
    })
    return JSONResponse(content=payload, headers=headers)

@app.get("/api/quant-analysis")
async def get_quant_analysis():
    """唯讀量化報表：比較目前進場方式的實際淨績效。"""
    return TradeHistoryAnalyzer.build_quant_report(engine.account.trades)


@app.get("/api/ma3-pivot-analysis")
async def get_ma3_pivot_analysis(
    symbol: str, timeframe: str = "1m", limit: int = 1000,
    horizon_bars: int = 5, target_atr: float = 0.30, stop_atr: float = 0.25,
):
    """分析 MA3 V/倒V 的尖銳度，不影響任何下單決策。"""
    if timeframe not in {"1m", "5m", "15m", "1h"}:
        raise HTTPException(status_code=400, detail="timeframe 僅支援 1m、5m、15m、1h")
    if not 50 <= limit <= 1500:
        raise HTTPException(status_code=400, detail="limit 必須介於 50 到 1500")
    try:
        frame = await engine.fetch_klines(symbol.strip(), timeframe=timeframe, limit=limit)
        if frame.empty:
            raise HTTPException(status_code=400, detail="無法獲取 K 線資料")
        return {
            "symbol": symbol.strip(), "timeframe": timeframe,
            **analyze_ma3_pivots(frame, horizon_bars, target_atr, stop_atr),
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))



@app.post("/api/ai-trade-analysis")
async def run_ai_trade_analysis(
    _same_origin: None = Depends(require_dashboard_control_origin),
):
    """要求自建 AI 立即重新分析已平倉交易；僅產生建議，不影響交易設定。"""
    analyzer = engine.symbol_rotation.trade_analysis
    analyzer.analysis["history_digest"] = ""
    analyzer.analysis["updated_at"] = 0.0

    if engine.is_running:
        engine.request_trade_analysis()
        return {
            "status": "queued",
            "message": "已交由自建 AI 重新分析，完成後會自動更新面板。",
            "analysis": analyzer.status(),
        }

    await analyzer.analyze_if_changed(engine.account.trades)
    return {
        "status": analyzer.status().get("status", "completed"),
        "message": "自建 AI 分析已完成。",
        "analysis": analyzer.status(),
    }

@app.post("/api/restart")
@app.post("/api/toggle")
async def toggle_bot(
    _same_origin: None = Depends(require_dashboard_control_origin),
):
    async with _bot_control_lock:
        if os.path.exists(BOT_PAUSED_FILE):
            os.remove(BOT_PAUSED_FILE)
        try:
            # A completed task can leave is_running=True. Always tear down the
            # old task set before creating a fresh one so restart is reliable.
            if engine.is_running or getattr(engine, "task", None) is not None:
                await engine.stop()
            await engine.start()
            await asyncio.sleep(0)
            main_task = getattr(engine, "task", None)
            if not engine.is_running:
                raise RuntimeError("啟動程序未建立主交易任務")
            if main_task is not None and main_task.done():
                error = main_task.exception()
                raise RuntimeError(f"主交易任務啟動後立即結束：{error or '未知原因'}")
        except Exception as exc:
            try:
                await engine.stop()
            except Exception as stop_exc:
                logger.error("Failed to clean up partial bot startup: %s", stop_exc)
            engine.account.log(f"❌ [手動啟動] 交易機器人啟動失敗：{exc}", "CRITICAL")
            raise HTTPException(status_code=503, detail=f"交易機器人啟動失敗：{exc}") from exc
    return {"is_running": True}

@app.post("/api/manual_order")
async def manual_order(
    req: ManualOrderRequest,
    request: Request,
    _same_origin: None = Depends(require_dashboard_control_origin),
):
        
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    
    # Rate Limiting: 5 requests per minute
    if client_ip not in _rate_limit_cache:
        _rate_limit_cache[client_ip] = []
    _rate_limit_cache[client_ip] = [t for t in _rate_limit_cache[client_ip] if now - t < 60]
    if len(_rate_limit_cache[client_ip]) >= 5:
        raise HTTPException(status_code=429, detail="Too Many Requests")
    _rate_limit_cache[client_ip].append(now)
    
    # Idempotency Check
    if req.request_id:
        if req.request_id in _idempotency_cache:
            return {"status": "success", "message": f"Duplicate request ignored"}
        _idempotency_cache.add(req.request_id)
        if len(_idempotency_cache) > 1000:  # Prevent memory leak
            _idempotency_cache.clear()

    from core.services.manual_order_service import process_manual_order
    import logging
    logger = logging.getLogger(__name__)
    
    try:
        result = await process_manual_order(
            symbol=req.symbol.strip(),
            side=req.side.upper(),
            amount=req.amount,
            quantity=req.quantity,
            price=req.price
        )
        if not result["success"]:
            logger.error(f"Manual order failed: {result}")
            raise HTTPException(status_code=result.get("status_code", 400), detail=result.get("detail", "Error"))
            
        logger.info(f"Manual order success: {result}")
        return {"status": "success", "message": result.get("message", "Order placed")}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Manual order exception: {e}")
        raise HTTPException(status_code=500, detail="Internal Server Error")

@app.get("/api/export_trades")
async def export_trades(date: str = None):
    """匯出交易明細 (CSV)。date 格式 YYYY-MM-DD（台北時區），不帶則匯出全部交易紀錄"""
    fieldnames = [
        "id", "time", "symbol", "action", "side", "price", "qty", "amount",
        "fee", "pnl", "status", "leverage", "signal_score", "reason", "sl", "tp"
    ]
    # trades 是新到舊排列 (insert(0, ...))，匯出時改成舊到新，方便照時間順序閱讀
    all_trades = list(reversed(all_historical_trades()))

    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="date 格式須為 YYYY-MM-DD")
        selected_trades = [t for t in all_trades if trade_date_str(t) == date]
    else:
        selected_trades = all_trades

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for t in selected_trades:
        row = {k: t.get(k, "") for k in fieldnames}
        row["id"] = excel_text(t.get("id"))
        row["time"] = excel_text(t.get("time"))
        writer.writerow(row)

    label = date if date else "all"
    filename = f"trade_history_{label}_{get_taipei_now_str('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=output.getvalue().encode("utf-8-sig"),  # BOM 確保 Excel 開啟中文不亂碼
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Total-Records": str(len(selected_trades)),
        }
    )

@app.post("/api/manual_close")
async def manual_close(
    req: ManualCloseRequest,
    _same_origin: None = Depends(require_dashboard_control_origin),
):
    symbol = req.symbol.strip()
    if not symbol:
        raise HTTPException(status_code=422, detail="缺少幣種")

    # Closing is idempotent: a repeated click or an auto-exit racing this
    # request must never submit a second reduce-only order or look like a
    # server failure to the UI.
    account = engine.account
    if symbol in account.closing_lock:
        return {"status": "closing", "message": f"{symbol} 平倉處理中"}
    position = account.positions.get(symbol)
    if position is None:
        return {"status": "already_closed", "message": f"{symbol} 已平倉"}

    price = engine.tickers.get(symbol)
    if not price:
        price = float(position.get("mark_price") or position.get("entry_price", 0.0))

    # 統一帳務：平倉前擷取持倉快照，平倉成功後結算淨損益至與自動交易共用的 tracker。
    pre_side = str(position.get("side", "")).upper()
    pre_entry = float(position.get("entry_price", 0.0))
    pre_qty = float(position.get("qty", 0.0))
    # 擷取開倉時間（秒 → 毫秒），供 K 線 marker 正確定位
    _raw_open_ts = float(position.get("open_timestamp") or position.get("open_timestamp_ms") or 0.0)
    pre_open_ts_ms = _raw_open_ts * 1000.0 if 0 < _raw_open_ts < 1e12 else _raw_open_ts
    # 平倉前解析 Step 4 狀態機與 position_id：手動平倉必須同步結清 Step 4 帳務與
    # 持倉，否則 SM 殘留 current_position 會鎖死開倉、K 線進場線與當前損益持續跳動。
    pre_position_uid = str(position.get("position_uid") or position.get("position_id") or "")
    _step4_sm, _close_position_id = _resolve_manual_close_sm_and_uid(symbol, pre_position_uid)

    success = await account.close_position(symbol, price, "手動平倉", is_manual=True)
    if success:
        _settle_manual_close_into_tracker(
            symbol=symbol, side=pre_side, entry_price=pre_entry, qty=pre_qty,
            close_price=price, close_reason="手動平倉",
            open_timestamp_ms=pre_open_ts_ms,
            position_id=_close_position_id,
        )
        _apply_manual_close_step4_cleanup(
            symbol=symbol, sm=_step4_sm, side=pre_side,
            entry_price=pre_entry, qty=pre_qty, close_price=price,
        )
        engine.release_manual_close_state(symbol)
        account.log(
            f"🤖 [手動平倉交棒] {symbol} 後續由機器人重新判斷趨勢與進場",
            "INFO",
        )
        return {"status": "success", "message": f"手動平倉 {symbol}"}
    if symbol in account.closing_lock or symbol not in account.positions:
        return {"status": "closing", "message": f"{symbol} 平倉處理中"}
    raise HTTPException(status_code=502, detail="平倉委託失敗，請稍後再試")


@app.post("/api/reset_account")
async def reset_account(
    _same_origin: None = Depends(require_dashboard_control_origin),
):
    async with _bot_control_lock:
        was_running = bool(getattr(engine, "is_running", False))
        if was_running:
            await engine.stop()
        try:
            return _reset_account_state()
        finally:
            if was_running:
                await engine.start()


def _reset_account_state():
    """清空帳戶所有狀態（損益、交易記錄、持倉、圖表打點），重新從初始餘額開始。"""
    reset_state = getattr(engine.account, "reset_state", None)
    if callable(reset_state):
        reset_state()
        # 1. 重置 PaperAccountTracker
        tracker = getattr(engine, "_paper_tracker", None)
        if tracker and hasattr(tracker, "reset"):
            try:
                tracker.reset()
            except Exception as e:
                logger.warning(f"[RESET] tracker.reset error: {e}")
        # Clear live Step 4 state machines too; deleting their JSON files alone
        # lets the still-running in-memory OPEN state write itself back later.
        step4_sms = getattr(engine, "_step4_state_machines", {})
        if isinstance(step4_sms, dict):
            for sm in step4_sms.values():
                reset_sm = getattr(sm, "reset", None)
                if callable(reset_sm):
                    reset_sm()
        step4_guards = getattr(engine, "_step4_exec_guards", {})
        if isinstance(step4_guards, dict):
            for guard in step4_guards.values():
                reset_guard = getattr(guard, "reset", None)
                if callable(reset_guard):
                    reset_guard()
        # 2. 清空 logs/paper_trades.jsonl
        log_file = getattr(tracker, "log_file_path", "logs/paper_trades.jsonl") if tracker else "logs/paper_trades.jsonl"
        from core.models.paper_account_tracker import resolve_log_file_path

        target_path = resolve_log_file_path(log_file)
        if os.path.exists(target_path):
            try:
                with open(target_path, "w", encoding="utf-8") as f:
                    pass
            except Exception as e:
                logger.warning(f"[RESET] clear {target_path} error: {e}")
        # 3. 清空狀態機持久化檔案、SQLite 歷史交易表、稽核日誌、AI 復盤快取與風控狀態
        import glob
        import sqlite3
        for sm_path in glob.glob("data/state_machine_*.json"):
            try:
                os.remove(sm_path)
            except Exception:
                pass
        for extra_file in ("data/ai_trade_analysis.json", "data/lobster_risk_state.json"):
            if os.path.exists(extra_file):
                try:
                    os.remove(extra_file)
                except Exception:
                    pass
        if os.path.exists("logs/order_audit_trail.jsonl"):
            try:
                with open("logs/order_audit_trail.jsonl", "w", encoding="utf-8"):
                    pass
            except Exception:
                pass
        if os.path.exists("data/trading.db"):
            try:
                _con = sqlite3.connect("data/trading.db")
                _cur = _con.cursor()
                for _tbl in ("execution_transactions", "execution_state_cas"):
                    try:
                        _cur.execute(f"DELETE FROM {_tbl}")
                    except Exception:
                        pass
                _con.commit()
                _con.close()
            except Exception as e:
                logger.warning(f"[RESET] clear trading.db error: {e}")
        try:
            from core.services.entry_firewall import (
                _NORMAL_OPEN_15M_TS,
                _CONSEC_LOSS_STATE,
                _ENTRY_RATE_TIMESTAMPS,
            )
            _NORMAL_OPEN_15M_TS.clear()
            _CONSEC_LOSS_STATE.clear()
            _ENTRY_RATE_TIMESTAMPS.clear()
        except Exception:
            pass
        runners = getattr(engine, "_runners", {})
        for sym, runner in runners.items():
            sm = getattr(runner, "state_machine", None)
            if sm and hasattr(sm, "reset"):
                try:
                    sm.reset()
                except Exception:
                    pass
        return {"status": "success", "message": "帳戶已重置，損益、歷史明細與圖表標記已徹底清空"}
    raise HTTPException(
        status_code=501,
        detail="此交易所帳戶不支援本機重置；本機操作不會清除交易所持倉或重設餘額。",
    )


async def _load_klines(symbol: str, timeframe: str, limit: int, include_live: bool):
    """取得K線、均線與策略使用的 Keltner Channel 提供給前端圖表"""
    try:
        # Chart refreshes must not depend on the trading loop's per-symbol REST cooldown.
        df = await asyncio.wait_for(
            fetch_chart_klines(
                engine.exchange, symbol, timeframe=timeframe, limit=limit,
                keep_live=include_live, max_retries=1,
            ),
            timeout=4.0,
        )
        if df.empty:
            raise HTTPException(status_code=400, detail="無法獲取 K 線資料")
        interval_seconds = int(timeframe[:-1]) * {
            "m": 60, "h": 3600, "d": 86400,
        }[timeframe[-1]]
        latest_ms = float(df.iloc[-1]["timestamp"])
        max_age_ms = (interval_seconds * (1 if include_live else 2) + 15) * 1000
        if not math.isfinite(latest_ms) or time.time() * 1000 - latest_ms > max_age_ms:
            raise HTTPException(status_code=503, detail="K 線行情已過期，正在重試")
            
        # 計算 MA
        df['MA3'] = df['close'].rolling(window=3).mean()
        df['MA5'] = df['close'].rolling(window=5).mean()
        df['MA15'] = df['close'].rolling(window=15).mean()
        df['MA99'] = df['close'].rolling(window=99).mean()
        indicators = engine.strategy.compute_indicators(df)
        from core.services.candle_data import confirmed_kc_midline_slope

        direction_frame = df.copy()
        direction_frame["kc_middle"] = indicators["ema_20"]
        kc_slope = confirmed_kc_midline_slope(direction_frame)
        kc_direction = (
            "UP" if kc_slope is not None and kc_slope > 0
            else "DOWN" if kc_slope is not None and kc_slope < 0
            else "FLAT" if kc_slope == 0 else "UNKNOWN"
        )
        mapped_5m_by_index = {}
        if timeframe == "1m":
            try:
                from core.services.mapped_5m_kc import rolling_mapped_5m_kc_midline
                frame_5m = (
                    getattr(engine, "_macro_trend_frame_5m", {}) or {}
                ).get(symbol)
                if frame_5m is None or frame_5m.empty:
                    frame_5m = await asyncio.wait_for(
                        fetch_chart_klines(
                            engine.exchange, symbol, timeframe="5m", limit=100,
                            keep_live=True, max_retries=1,
                        ),
                        timeout=4.0,
                    )
                    if frame_5m is not None and not frame_5m.empty:
                        frame_5m = engine.strategy.compute_indicators(frame_5m.copy())
                mapped_values = rolling_mapped_5m_kc_midline(df, frame_5m)
                if len(mapped_values) == len(df):
                    mapped_5m_by_index = dict(zip(df.index, mapped_values))
            except Exception as exc:
                logger.warning("CHART_MAPPED_5M_KC_UNAVAILABLE symbol=%s error=%s", symbol, exc)
        trade_markers = {}
        # 1. 彙整所有成交事件（包括 paper_trades.jsonl 中的歷史開平倉）
        marker_events = []
        closed_position_ids = set()
        closed_open_timestamps = set()
        tracker = getattr(engine, "_paper_tracker", None)
        log_file = getattr(tracker, "log_file_path", "logs/paper_trades.jsonl") if tracker else "logs/paper_trades.jsonl"
        from core.models.paper_account_tracker import resolve_log_file_path

        target_path = resolve_log_file_path(log_file)
        if os.path.exists(target_path):
            try:
                ledger_records = []
                with open(target_path, "r", encoding="utf-8") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError as exc:
                            logger.debug("[API] invalid paper trade marker record: %s", exc)
                            continue
                        if isinstance(record, dict):
                            ledger_records.append(record)
                ledger_records = [
                    record for record in ledger_records
                    if str(record.get("symbol") or "") == symbol
                ]
                for data in ledger_records:
                    extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
                    reason = str(data.get("reason") or "")
                    rec_type = str(data.get("record_type") or "").upper()
                    is_open_record = rec_type == "OPEN" or reason.upper() in ("OPEN_LONG", "OPEN_SHORT")
                    if is_open_record or str(extra.get("action") or "").upper() == "CLOSE_PARTIAL":
                        continue
                    position_id = str(data.get("position_uid") or data.get("position_id") or "")
                    if position_id:
                        closed_position_ids.add(position_id)
                    try:
                        raw_open_ts = float(
                            data.get("open_timestamp_ms")
                            or extra.get("open_timestamp_ms")
                            or 0.0
                        )
                    except (TypeError, ValueError, OverflowError):
                        raw_open_ts = 0.0
                    if 0 < raw_open_ts < 1e12:
                        raw_open_ts *= 1000.0
                    if raw_open_ts > 0:
                        closed_open_timestamps.add(int(raw_open_ts))

                for data in ledger_records:
                    try:
                        side = str(data.get("side") or "LONG").upper()
                        ts = float(data.get("timestamp") or 0.0)
                        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
                        entry_p = float(data.get("entry_price") or 0.0)
                        exit_p = float(data.get("exit_price") or entry_p)
                        reason = str(data.get("reason") or "")
                        rec_type = str(data.get("record_type") or "").upper()
                        if rec_type == "OPEN" or reason.upper() in ("OPEN_LONG", "OPEN_SHORT"):
                            if ts > 0 and entry_p > 0:
                                marker_events.append({
                                    "action": f"OPEN_{side}",
                                    "price": entry_p,
                                    "timestamp": ts,
                                    "reason": str(extra.get("entry_reason") or "順勢進場開倉"),
                                })
                            continue
                        # A close record is sufficient to reconstruct its entry
                        # marker if an older/missing OPEN ledger row was lost.
                        # The open timestamp is persisted by manual and automatic
                        # close paths; the nested snapshot covers older records.
                        position_snapshot = extra.get("position_snapshot")
                        if not isinstance(position_snapshot, dict):
                            position_snapshot = {}
                        try:
                            raw_open_ts = float(
                                data.get("open_timestamp_ms")
                                or extra.get("open_timestamp_ms")
                                or position_snapshot.get("open_timestamp_ms")
                                or position_snapshot.get("open_timestamp")
                                or 0.0
                            )
                        except (TypeError, ValueError, OverflowError):
                            raw_open_ts = 0.0
                        if 0 < raw_open_ts < 1e12:
                            raw_open_ts *= 1000.0
                        if raw_open_ts > 0 and entry_p > 0:
                            marker_events.append({
                                "action": f"OPEN_{side}",
                                "price": entry_p,
                                "timestamp": raw_open_ts,
                                "reason": str(
                                    extra.get("entry_reason")
                                    or "歷史平倉紀錄補回開倉標記"
                                ),
                            })
                        if ts > 0 and exit_p > 0:
                            close_action = (
                                f"PARTIAL_CLOSE_{side}"
                                if str(extra.get("action") or "").upper() == "CLOSE_PARTIAL"
                                else f"CLOSE_{side}"
                            )
                            marker_events.append({
                                "action": close_action,
                                "price": exit_p,
                                "timestamp": ts,
                                "reason": reason,
                            })
                    except Exception:
                        continue
            except Exception as e:
                logger.debug(f"[API] parse paper_trades for markers error: {e}")

        # 2. 若帳本尚未產生 OPEN 事件，以目前有效持倉補上即時開倉標記。
        from core.symbol_aliases import to_canonical_display_symbol
        active_positions = []
        account_positions = getattr(engine.account, "positions", {})
        if isinstance(account_positions, dict):
            for account_symbol, position in account_positions.items():
                if (
                    isinstance(position, dict)
                    and to_canonical_display_symbol(
                        position.get("symbol") or account_symbol
                    ) == to_canonical_display_symbol(symbol)
                ):
                    active_positions.append(position)

        step4_sms = getattr(engine, "_step4_state_machines", {})
        if isinstance(step4_sms, dict) and symbol in step4_sms:
            cur_sm = step4_sms[symbol]
            position = getattr(cur_sm, "current_position", None)
            if _step4_position_has_confirmed_open_ledger(symbol, cur_sm):
                to_dict = getattr(position, "to_dict", None)
                active_positions.append(to_dict() if callable(to_dict) else position)

        for position in active_positions:
            if not isinstance(position, dict):
                logger.warning(
                    "CHART_ACTIVE_POSITION_MARKER_INVALID symbol=%s reason=INVALID_POSITION",
                    symbol,
                )
                continue
            extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
            side_value = position.get("side")
            side_str = str(getattr(side_value, "value", side_value) or "").upper()
            try:
                entry_price = float(position.get("entry_price") or 0.0)
                raw_open_ts = float(
                    position.get("open_timestamp_ms")
                    or position.get("entry_timestamp_ms")
                    or position.get("open_timestamp")
                    or 0.0
                )
            except (TypeError, ValueError, OverflowError):
                logger.warning(
                    "CHART_ACTIVE_POSITION_MARKER_INVALID symbol=%s reason=INVALID_PRICE_OR_TIME",
                    symbol,
                )
                continue
            if raw_open_ts < 1e11:
                raw_open_ts *= 1000.0
            position_id = str(
                position.get("position_uid")
                or position.get("position_id")
                or extra.get("position_uid")
                or extra.get("position_id")
                or ""
            )
            is_known_closed = (
                position_id in closed_position_ids
                or any(
                    abs(raw_open_ts - closed_ts) < 2000.0
                    for closed_ts in closed_open_timestamps
                )
            )
            if (
                side_str not in ("LONG", "SHORT")
                or not math.isfinite(entry_price)
                or entry_price <= 0
                or not math.isfinite(raw_open_ts)
                or raw_open_ts <= 0
            ):
                logger.warning(
                    "CHART_ACTIVE_POSITION_MARKER_INVALID symbol=%s reason=INVALID_POSITION_FIELDS",
                    symbol,
                )
                continue
            if is_known_closed:
                continue
            action = f"OPEN_{side_str}"
            if any(
                event.get("action") == action
                and abs(float(event.get("timestamp") or 0.0) - raw_open_ts) < 2000.0
                for event in marker_events
            ):
                continue
            marker_events.append({
                "action": action,
                "price": entry_price,
                "timestamp": raw_open_ts,
                "reason": str(
                    position.get("reason")
                    or extra.get("entry_reason")
                    or "順勢開倉"
                ),
            })

        # 3. 非紙交易模式相容傳統帳戶成交。紙交易 UI 的帳本來源是
        # PaperAccountTracker/Step4；再混入 legacy PaperAccount.trades 會把
        # 兩套獨立模擬流程顯示成同一個商品的重複買多/賣空。
        if not PAPER_TRADING:
            for trade in getattr(engine.account, "trades", []):
                if trade.get("symbol") != symbol:
                    continue
                act = str(trade.get("action") or "")
                if act in ("OPEN_LONG", "OPEN_SHORT", "CLOSE_LONG", "CLOSE_SHORT", "PARTIAL_CLOSE_LONG", "PARTIAL_CLOSE_SHORT"):
                    try:
                        ts = float(trade.get("id") or 0.0)
                        p = float(
                            trade.get("avgPrice")
                            or trade.get("avg_price")
                            or trade.get("fill_price")
                            or trade.get("price")
                            or 0.0
                        )
                    except (TypeError, ValueError, OverflowError):
                        logger.warning(
                            "CHART_TRADE_MARKER_INVALID symbol=%s action=%s",
                            symbol, act,
                        )
                        continue
                    if not math.isfinite(ts) or ts <= 0 or not math.isfinite(p) or p <= 0:
                        logger.warning(
                            "CHART_TRADE_MARKER_INVALID symbol=%s action=%s",
                            symbol, act,
                        )
                        continue
                    if ts > 0 and p > 0:
                        marker_events.append({
                            "action": act,
                            "price": p,
                            "timestamp": ts,
                            "reason": str(trade.get("reason") or ""),
                        })

        # 4. 映射到 K 線柱
        seen_marker_events = set()
        for event in marker_events:
            event_ts = event["timestamp"]
            matching_bars = df.index[
                (df["timestamp"] <= event_ts)
                & (event_ts < df["timestamp"] + interval_seconds * 1000)
            ]
            if len(matching_bars) == 0:
                continue
            marker_index = matching_bars[-1]
            marker_key = (
                int(marker_index),
                str(event.get("action") or ""),
            )
            if marker_key in seen_marker_events:
                continue
            seen_marker_events.add(marker_key)
            trade_markers.setdefault(marker_index, []).append({
                "action": event["action"],
                "reason": event.get("reason") or "",
                "price": event.get("price"),
                "timestamp": event_ts,
            })
        
        prealert = engine.pivot_prealerts.get(symbol, {})
        if prealert and time.time() - float(prealert.get("updated_at") or 0.0) < 180.0:
            matching_bars = df.index[df["timestamp"] <= int(prealert.get("timestamp") or 0)]
            if len(matching_bars) > 0:
                trade_markers.setdefault(matching_bars[-1], []).append({
                    "action": prealert.get("action"),
                    "reason": "1m pivot pre-alert; no order sent",
                    "price": None,
                })

        chop_markers = {}
        for event in engine._channel_chop_events.get(symbol, []):
            event_timestamp = int(event.get("timestamp") or 0)
            matching_bars = df.index[df["timestamp"] <= event_timestamp]
            if len(matching_bars) == 0:
                continue
            chop_markers.setdefault(matching_bars[-1], []).append({
                "action": event.get("action"),
                "reason": event.get("reason") or "",
                "timestamp": event_timestamp,
            })

        channel_markers = {}
        for event in engine._channel_signal_events.get(symbol, []):
            event_timestamp = int(event.get("timestamp") or 0)
            matching_bars = df.index[df["timestamp"] <= event_timestamp]
            if len(matching_bars) == 0:
                continue
            channel_markers.setdefault(matching_bars[-1], []).append({
                "action": event.get("action"),
                "reason": event.get("reason") or "",
                "label": event.get("label") or event.get("reason") or "",
                "timestamp": event_timestamp,
            })

        block_markers = {}
        entry_diagnostics = []
        # 1. 讀取 engine._entry_gate_diagnostics
        gate_diagnostics = getattr(engine, "_entry_gate_diagnostics", {})
        for (diag_sym, diag_side, diag_stage), diag_val in gate_diagnostics.items():
            if diag_sym != symbol or not isinstance(diag_val, (tuple, list)) or len(diag_val) < 2:
                continue
            bar_ts, reason = diag_val[0], str(diag_val[1])
            if not any(kw in reason for kw in ("REJECT", "BLOCKED", "FAIL", "VETO", "CHOP", "WAIT_")):
                continue
            if reason in ("NONE", "PASSED", "FILLED", "VALIDATING"):
                continue
            matching_bars = df.index[df["timestamp"] <= float(bar_ts or 0)]
            if len(matching_bars) == 0:
                continue
            marker_idx = matching_bars[-1]
            short_r, full_r = parse_intercept_info(reason)
            block_markers.setdefault(marker_idx, []).append({
                "action": "BLOCK",
                "side": diag_side,
                "stage": diag_stage,
                "reason": full_r,
                "short_reason": short_r,
            })

        # 2. 讀取 engine._intercept_events (若有)
        for event in getattr(engine, "_intercept_events", {}).get(symbol, []):
            event_ts = int(event.get("timestamp") or 0)
            if event_ts >= int(df["timestamp"].iloc[-1]) + interval_seconds * 1000:
                continue
            matching_bars = df.index[df["timestamp"] <= event_ts]
            if len(matching_bars) == 0:
                continue
            marker_idx = matching_bars[-1]
            reason = str(event.get("reason") or "")
            short_r, full_r = parse_intercept_info(reason)
            entry_diagnostics.append({
                "timestamp": int(df.loc[marker_idx, "timestamp"]),
                "side": str(event.get("side") or "NONE").upper(),
                "stage": str(event.get("stage") or "GATE"),
                "reason": full_r,
                "short_reason": short_r or reason[:48],
            })
            block_markers.setdefault(marker_idx, []).append({
                "action": "BLOCK",
                "side": event.get("side", "NONE"),
                "stage": event.get("stage", "GATE"),
                "reason": full_r,
                "short_reason": short_r,
            })
        entry_diagnostics.sort(key=lambda item: item["timestamp"], reverse=True)
        entry_diagnostics = entry_diagnostics[:100]

        # 3. 即時狀態診斷與 entry_block 構建（持倉時不顯示進場攔截，顯示持倉橫幅）
        entry_block = None
        latest_reason = None
        latest_side = None
        active_pos = engine.account.positions.get(symbol)
        has_active_pos = bool(active_pos and abs(float(active_pos.get("amount") or 0.0)) > 0)

        if not has_active_pos:
            for s in ("SHORT", "LONG", "NONE"):
                val = gate_diagnostics.get((symbol, s, "SIGNAL")) or gate_diagnostics.get((symbol, s, "EXECUTION"))
                if val and len(val) >= 2 and any(kw in str(val[1]) for kw in ("WAIT_", "BLOCKED_", "REJECT_", "VETO_", "CHOP")):
                    latest_reason = str(val[1])
                    latest_side = s
                    break

            # 若最新 K 棒處於軌外或有動能，即時比對通道與趨勢
            if len(df) > 0:
                last_row = df.iloc[-1]
                last_close = float(last_row.get("close") or 0.0)
                last_kc_up = float(indicators.iloc[-1].get("kc_upper") or 0.0)
                last_kc_low = float(indicators.iloc[-1].get("kc_lower") or 0.0)
                if last_close > last_kc_up and last_kc_up > 0:
                    if kc_slope is not None and kc_slope <= 0:
                        latest_reason = "BLOCKED_LONG_ON_BEARISH_TREND"
                        latest_side = "LONG"
                elif last_close < last_kc_low and last_kc_low > 0:
                    if kc_slope is not None and kc_slope >= 0:
                        latest_reason = "BLOCKED_SHORT_ON_BULLISH_TREND"
                        latest_side = "SHORT"

            if latest_reason:
                short_r, full_r = parse_intercept_info(latest_reason)
                entry_block = {
                    "message": "🚫",
                    "detail": full_r,
                    "reason": latest_reason,
                    "short_reason": short_r,
                    "side": latest_side,
                }
                if len(df) > 0:
                    last_idx = df.index[-1]
                    block_markers.setdefault(last_idx, []).append({
                        "action": "BLOCK",
                        "side": latest_side or "NONE",
                        "stage": "LIVE",
                        "reason": full_r,
                        "short_reason": short_r,
                    })

        # 與後端完全同源的已收線 3M EMA3（3 分鐘桶重採樣 + ewm(span=3, adjust=False)）與 5M EMA5（5 分鐘桶重採樣 + ewm(span=5, adjust=False)）
        ema3_3m_by_index = {}
        ema5_5m_by_index = {}
        ema10_5m_by_index = {}
        try:
            _df_c = df[df["is_closed"] != False] if "is_closed" in df.columns else df  # noqa: E712
            if len(_df_c) >= 3:
                _ts_c = pd.to_numeric(_df_c["timestamp"], errors="coerce")
                _ts_ms = _ts_c.where(_ts_c >= 1e11, _ts_c * 1000.0)
                try:
                    from core.services.pending_reversal_gate import PLAN_A_CONFIG as _plan_a_cfg
                    _fast_3m_span = int(_plan_a_cfg.get("fast_ema_3m_span", 7))
                except Exception:
                    _fast_3m_span = 7
                _b3 = (_ts_ms // 180_000).astype("int64") * 180_000
                _g3 = _df_c.assign(_b3=_b3).groupby("_b3", sort=True)["close"].last()
                _ema3_3m_s = _g3.astype(float).ewm(span=_fast_3m_span, adjust=False).mean()
                _b3_keys = list(_ema3_3m_s.index)
                _b3_vals = list(_ema3_3m_s.values)

                _b5 = (_ts_ms // 300_000).astype("int64") * 300_000
                _g5 = _df_c.assign(_b5=_b5).groupby("_b5", sort=True)["close"].last()
                _ema5_5m_s = _g5.astype(float).ewm(span=7, adjust=False).mean()
                _b5_keys = list(_ema5_5m_s.index)
                _b5_vals = list(_ema5_5m_s.values)

                _ema10_5m_s = _g5.astype(float).ewm(span=10, adjust=False).mean()
                _b10_keys = list(_ema10_5m_s.index)
                _b10_vals = list(_ema10_5m_s.values)

                for idx_i, row_i in df.iterrows():
                    _t_ms = int(float(row_i["timestamp"]) * 1000.0) if float(row_i["timestamp"]) < 1e11 else int(float(row_i["timestamp"]))
                    _cur_b3 = (_t_ms // 180_000) * 180_000
                    _val3 = None
                    for _bk, _bv in zip(_b3_keys, _b3_vals):
                        if _bk <= _cur_b3 and pd.notna(_bv):
                            _val3 = float(_bv)
                        elif _bk > _cur_b3:
                            break
                    if _val3 is not None:
                        ema3_3m_by_index[idx_i] = _val3

                    _cur_b5 = (_t_ms // 300_000) * 300_000
                    _val5 = None
                    for _bk, _bv in zip(_b5_keys, _b5_vals):
                        if _bk <= _cur_b5 and pd.notna(_bv):
                            _val5 = float(_bv)
                        elif _bk > _cur_b5:
                            break
                    if _val5 is not None:
                        ema5_5m_by_index[idx_i] = _val5

                    _val10 = None
                    for _bk, _bv in zip(_b10_keys, _b10_vals):
                        if _bk <= _cur_b5 and pd.notna(_bv):
                            _val10 = float(_bv)
                        elif _bk > _cur_b5:
                            break
                    if _val10 is not None:
                        ema10_5m_by_index[idx_i] = _val10
        except Exception:
            ema3_3m_by_index = {}
            ema5_5m_by_index = {}
            ema10_5m_by_index = {}

        # 準備資料
        result = []
        for index, row in df.iterrows():
            # TradingView 需要的 time 是 unix timestamp (seconds)
            time_sec = int(row['timestamp'] / 1000)
            result.append({
                "time": time_sec,
                "open": row['open'],
                "high": row['high'],
                "low": row['low'],
                "close": row['close'],
                "ma3": None if pd.isna(row['MA3']) else row['MA3'],
                "ma5": None if pd.isna(row['MA5']) else row['MA5'],
                "ma15": None if pd.isna(row['MA15']) else row['MA15'],
                "ma99": None if pd.isna(row['MA99']) else row['MA99'],
                "atr": None if pd.isna(indicators.loc[index, 'atr']) else indicators.loc[index, 'atr'],
                "kc_upper": None if pd.isna(indicators.loc[index, 'kc_upper']) else indicators.loc[index, 'kc_upper'],
                "kc_middle": None if pd.isna(indicators.loc[index, 'ema_20']) else indicators.loc[index, 'ema_20'],
                "kc_middle_5m_mapped": ema3_3m_by_index.get(index, mapped_5m_by_index.get(index)),
                "ema_fast_3m_mapped": ema3_3m_by_index.get(index),
                "ema10_5m_mapped": ema10_5m_by_index.get(index),
                "ema5_5m_mapped": ema5_5m_by_index.get(index),
                "kc_lower": None if pd.isna(indicators.loc[index, 'kc_lower']) else indicators.loc[index, 'kc_lower'],
                "trade_markers": trade_markers.get(index, []),
                "chop_markers": chop_markers.get(index, []),
                "channel_markers": channel_markers.get(index, []),
                "block_markers": block_markers.get(index, []),
                "is_live": bool(
                    include_live and index == df.index[-1]
                    and not bool(df.loc[index, "is_closed"])
                ),
            })

        pos_info = None
        if has_active_pos and active_pos:
            pos_info = {
                "side": str(active_pos.get("side", "")).upper(),
                "amount": abs(float(active_pos.get("amount", 0.0))),
                "entry_price": float(active_pos.get("entry_price", 0.0)),
                "unrealized_pnl": float(active_pos.get("unrealized_pnl", 0.0)),
                "pnl_pct": float(active_pos.get("pnl_pct", 0.0)),
            }

        exit_monitor = {"status": "NOT_APPLICABLE", "label": "—"}
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(symbol):
            state_machines = getattr(engine, "_step4_state_machines", {})
            state_machine = state_machines.get(symbol) if isinstance(state_machines, dict) else None
            snapshot = getattr(state_machine, "current_position", None)
            extra = getattr(snapshot, "extra", {}) if snapshot is not None else {}
            position_meta = getattr(engine.account, "position_meta", {}).get(symbol, {})
            from core.services.lobster_kc_exit_monitor import (
                LOBSTER_EXIT_STATE_KEY, exit_monitor_status,
            )
            exit_monitor = exit_monitor_status(
                (extra.get(LOBSTER_EXIT_STATE_KEY) if isinstance(extra, dict) else None)
                or (
                    position_meta.get(LOBSTER_EXIT_STATE_KEY)
                    if isinstance(position_meta, dict) else None
                ),
                has_position=bool(has_active_pos and active_pos),
            )

        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "data": result,
            "entry_diagnostics": entry_diagnostics,
            "entry_block": entry_block,
            "current_position": pos_info,
            "exit_monitor": exit_monitor,
            "kc_direction": kc_direction,
            "macro_trend": {"UP": "BULLISH", "DOWN": "BEARISH"}.get(kc_direction, "NEUTRAL"),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/klines")
async def get_klines(
    response: Response,
    symbol: str,
    timeframe: str = "5m",
    limit: int = 200,
    include_live: bool = False,
):
    """圖表 K 線快取與 single-flight；圖表故障不得拖慢交易資料流。"""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    if timeframe not in {"1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d"}:
        raise HTTPException(status_code=400, detail="不支援的 K 線週期")
    limit = max(20, min(int(limit), 500))
    key = (symbol, timeframe, limit, bool(include_live))
    now = time.monotonic()
    cached = _kline_cache.get(key)
    if cached and now - cached["saved_at"] < KLINE_CACHE_TTL_SECONDS:
        return {
            **cached["payload"],
            "cache": {"source": "cache", "age_seconds": round(now - cached["saved_at"], 2)},
        }

    task = _kline_inflight.get(key)
    if task is None:
        task = asyncio.create_task(_load_klines(symbol, timeframe, limit, include_live))
        _kline_inflight[key] = task
    try:
        payload = await asyncio.shield(task)
        saved_at = time.monotonic()
        _kline_cache[key] = {"payload": payload, "saved_at": saved_at}
        return {**payload, "cache": {"source": "live", "age_seconds": 0.0}}
    except Exception as exc:
        logger.warning(
            "CHART_KLINES_REFRESH_FAILED symbol=%s timeframe=%s error=%s",
            symbol, timeframe, exc,
        )
        cached = _kline_cache.get(key)
        if cached:
            age = time.monotonic() - cached["saved_at"]
            return {
                **cached["payload"],
                "cache": {"source": "stale", "age_seconds": round(age, 2)},
            }
        raise
    finally:
        if task.done() and _kline_inflight.get(key) is task:
            _kline_inflight.pop(key, None)
