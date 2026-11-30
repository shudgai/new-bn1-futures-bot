"""
Paper Account Tracker for Binance Futures Bot 2.0.

Provides dynamic notional order sizing, equity tracking, peak equity,
max drawdown calculation, and JSONL persistence for paper trading settlements.
"""

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def resolve_log_file_path(log_file_path: str) -> str:
    """Resolve relative tracker paths from the repository root, not process CWD.

    Services may be launched by systemd, a shell, or a supervisor with different
    working directories. Keeping the paper ledger anchored beside this package
    makes reads, resume, and appends use the same persistent JSONL file.
    """
    path = Path(log_file_path).expanduser()
    if not path.is_absolute():
        repository_root = Path(__file__).resolve().parents[2]
        path = repository_root / path
    return str(path.resolve())


@dataclass
class PaperTradeRecord:
    timestamp: int
    datetime: str
    symbol: str
    side: str
    entry_price: float
    exit_price: float
    qty: float
    realized_pnl: float
    balance_after: float
    peak_balance: float
    drawdown_pct: float
    max_drawdown_pct: float
    reason: str
    record_type: str = "CLOSE"  # "OPEN" | "CLOSE"
    extra: Dict[str, Any] = field(default_factory=dict)
    position_id: Optional[str] = None
    trade_uid: Optional[str] = None
    event_id: Optional[str] = None
    position_uid: Optional[str] = None
    transaction_id: Optional[str] = None
    flip_transaction_id: Optional[str] = None
    net_roi: Optional[float] = None
    wave_id: Optional[str] = None
    re_entry_count_in_wave: Optional[int] = None
    execution_status: str = "CONFIRMED"
    close_fee: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class PaperAccountTracker:
    """Tracks paper trading account equity, performance metrics, and dynamic position sizing."""

    def __init__(
        self,
        initial_balance: Optional[float] = None,
        order_fraction: Optional[float] = None,
        min_order_usdt: float = 5.0,
        max_order_usdt: Optional[float] = None,
        log_file_path: str = "logs/paper_trades.jsonl",
        auto_resume: bool = False,
    ):
        if initial_balance is None:
            initial_balance = float(os.getenv("PAPER_CAPITAL_USDT", "150.0"))
        if order_fraction is None:
            order_fraction = float(os.getenv("PAPER_ORDER_FRACTION", "0.98"))
        if max_order_usdt is None:
            max_order_usdt = float(os.getenv("MAX_ORDER_USDT", "10000.0"))

        self.initial_balance: float = float(initial_balance)
        self.current_balance: float = float(initial_balance)
        self.peak_balance: float = float(initial_balance)
        self.max_drawdown_pct: float = 0.0
        self.total_trades: int = 0
        self.winning_trades: int = 0
        self.losing_trades: int = 0
        self.breakeven_trades: int = 0
        self.total_realized_pnl: float = 0.0
        self.order_fraction: float = float(order_fraction)
        self.min_order_usdt: float = float(min_order_usdt)
        self.max_order_usdt: float = float(max_order_usdt)
        self.log_file_path: str = resolve_log_file_path(log_file_path)
        self.trade_history: List[PaperTradeRecord] = []
        self._records_by_trade_uid: Dict[str, PaperTradeRecord] = {}
        self._open_positions_by_id: Dict[str, PaperTradeRecord] = {}
        self._closed_positions_by_id: Dict[str, PaperTradeRecord] = {}
        if auto_resume:
            self._load_from_jsonl()

    def _load_from_jsonl(self) -> None:
        """Resume account state from persistent JSONL trade log if exists."""
        target_path = os.path.abspath(self.log_file_path)
        if not os.path.exists(target_path):
            return
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
            for line in lines:
                try:
                    data = json.loads(line)
                    bal = float(data.get("balance_after", self.current_balance))
                    peak = float(data.get("peak_balance", self.peak_balance))
                    max_dd = float(data.get("max_drawdown_pct", 0.0)) / 100.0
                    pnl = float(data.get("realized_pnl", 0.0))
                    self.current_balance = bal
                    self.peak_balance = max(self.peak_balance, peak)
                    self.max_drawdown_pct = max(self.max_drawdown_pct, max_dd)
                    record = PaperTradeRecord(
                        timestamp=int(data.get("timestamp", 0) or 0),
                        datetime=str(data.get("datetime", "")),
                        symbol=str(data.get("symbol", "")),
                        side=str(data.get("side", "")),
                        entry_price=float(data.get("entry_price", 0.0) or 0.0),
                        exit_price=float(data.get("exit_price", 0.0) or 0.0),
                        qty=float(data.get("qty", 0.0) or 0.0),
                        realized_pnl=pnl,
                        balance_after=bal,
                        peak_balance=peak,
                        drawdown_pct=float(data.get("drawdown_pct", 0.0) or 0.0),
                        max_drawdown_pct=float(data.get("max_drawdown_pct", 0.0) or 0.0),
                        reason=str(data.get("reason", "")),
                        record_type=str(data.get("record_type", "CLOSE")).upper(),
                        extra=dict(data.get("extra") or {}),
                        position_id=data.get("position_id"),
                        trade_uid=data.get("trade_uid"),
                        event_id=data.get("event_id"),
                        position_uid=data.get("position_uid") or data.get("position_id"),
                        transaction_id=data.get("transaction_id"),
                        flip_transaction_id=data.get("flip_transaction_id"),
                        net_roi=data.get("net_roi"),
                        wave_id=data.get("wave_id"),
                        re_entry_count_in_wave=data.get("re_entry_count_in_wave"),
                        execution_status=str(data.get("execution_status") or "CONFIRMED"),
                        close_fee=float(data.get("close_fee", 0.0) or 0.0),
                    )
                    if record.trade_uid:
                        self._records_by_trade_uid[record.trade_uid] = record
                    if record.position_id:
                        if record.record_type == "OPEN":
                            self._open_positions_by_id[record.position_id] = record
                            self._closed_positions_by_id.pop(record.position_id, None)
                        elif str(record.extra.get("action", "CLOSE_ALL")).upper() == "CLOSE_PARTIAL":
                            if isinstance(record.extra.get("position_snapshot"), dict):
                                self._open_positions_by_id[record.position_id] = record
                        else:
                            self._open_positions_by_id.pop(record.position_id, None)
                            self._closed_positions_by_id[record.position_id] = record
                    # OPEN 行：開倉費即時扣除已反映在 balance_after；
                    # 僅累加 total_realized_pnl（手動=自動同一帳務），不計入成交數。
                    if str(data.get("record_type", "CLOSE")).upper() == "OPEN":
                        self.total_realized_pnl += pnl
                        continue
                    self.total_realized_pnl += pnl
                    self.total_trades += 1
                    if pnl > 0.0001:
                        self.winning_trades += 1
                    elif pnl < -0.0001:
                        self.losing_trades += 1
                    else:
                        self.breakeven_trades += 1
                except Exception:
                    continue
        except Exception as exc:
            logger.warning("Failed to load historical paper trades from %s: %s", self.log_file_path, exc)

    def reset(self, initial_balance: Optional[float] = None) -> None:
        """Reset account tracker state."""
        bal = self.initial_balance if initial_balance is None else float(initial_balance)
        self.initial_balance = bal
        self.current_balance = bal
        self.peak_balance = bal
        self.max_drawdown_pct = 0.0
        self.total_trades = 0
        self.winning_trades = 0
        self.losing_trades = 0
        self.breakeven_trades = 0
        self.total_realized_pnl = 0.0
        self.trade_history.clear()
        self._records_by_trade_uid.clear()
        self._open_positions_by_id.clear()
        self._closed_positions_by_id.clear()

    def calculate_order_notional(
        self,
        balance: Optional[float] = None,
        order_fraction: Optional[float] = None,
        leverage: float = 1.0,
    ) -> float:
        """
        Dynamically calculate order notional size in USDT based on account balance.
        When leverage > 1, scales the 98% margin allocation by leverage (with fee buffer).
        """
        bal = self.current_balance if balance is None else float(balance)
        frac = self.order_fraction if order_fraction is None else float(order_fraction)
        lev = max(1.0, float(leverage or 1.0))

        # If balance is critically low, do not allow margin larger than balance
        if bal < self.min_order_usdt:
            return round(max(0.0, bal * lev), 2)

        target_margin = max(self.min_order_usdt, min(bal * frac, self.max_order_usdt))
        if lev > 1.0:
            from core.config import TAKER_FEE_RATE
            fee_buffer = 1.0 + lev * max(TAKER_FEE_RATE, 0.0)
            safe_margin = min(target_margin, (bal / fee_buffer) * frac)
            return round(safe_margin * lev, 2)
        return round(target_margin, 2)

    def on_realized_pnl(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        qty: float,
        realized_pnl: float,
        reason: str,
        extra: Optional[Dict[str, Any]] = None,
        close_fee: float = 0.0,
        position_id: Optional[str] = None,
        trade_uid: Optional[str] = None,
        event_id: Optional[str] = None,
        position_uid: Optional[str] = None,
        transaction_id: Optional[str] = None,
        flip_transaction_id: Optional[str] = None,
        net_roi: Optional[float] = None,
        wave_id: Optional[str] = None,
        re_entry_count_in_wave: Optional[int] = None,
        execution_status: str = "CONFIRMED",
    ) -> PaperTradeRecord:
        """
        Settle trade PnL, update balance, peak, drawdown, and append record to JSONL.

        `realized_pnl` 為價差損益 (raw PnL)。`close_fee` 為平倉手續費（開倉費已由
        on_open 即時扣除），兩者共同構成淨損益並累加至 total_realized_pnl，
        同時 current_balance 精確累加 (realized_pnl - close_fee)，確保
        account_balance = initial_balance + total_pnl 恆成立。
        """
        if trade_uid and trade_uid in self._records_by_trade_uid:
            return self._records_by_trade_uid[trade_uid]

        net_pnl = realized_pnl - float(close_fee)
        next_balance = self.current_balance + net_pnl
        next_peak = max(self.peak_balance, next_balance)

        current_dd = (
            (next_peak - next_balance) / next_peak
            if next_peak > 0
            else 0.0
        )
        next_max_drawdown = max(self.max_drawdown_pct, current_dd)

        now = datetime.now(timezone.utc)
        record = PaperTradeRecord(
            timestamp=int(now.timestamp() * 1000),
            datetime=now.isoformat(),
            symbol=symbol,
            side=side,
            entry_price=round(entry_price, 6),
            exit_price=round(exit_price, 6),
            qty=round(qty, 4),
            realized_pnl=round(net_pnl, 4),
            balance_after=round(next_balance, 4),
            peak_balance=round(next_peak, 4),
            drawdown_pct=round(current_dd * 100, 2),
            max_drawdown_pct=round(next_max_drawdown * 100, 2),
            reason=reason,
            record_type="CLOSE",
            extra=extra or {},
            position_id=position_id,
            trade_uid=trade_uid,
            event_id=event_id or uuid.uuid4().hex,
            position_uid=position_uid or position_id,
            transaction_id=transaction_id,
            flip_transaction_id=flip_transaction_id,
            net_roi=net_roi,
            wave_id=wave_id,
            re_entry_count_in_wave=re_entry_count_in_wave,
            execution_status=execution_status,
            close_fee=float(close_fee),
        )
        self._append_to_jsonl(record)

        self.total_trades += 1
        self.total_realized_pnl += net_pnl
        self.current_balance = next_balance
        self.peak_balance = next_peak
        self.max_drawdown_pct = next_max_drawdown
        if net_pnl > 0.0001:
            self.winning_trades += 1
        elif net_pnl < -0.0001:
            self.losing_trades += 1
        else:
            self.breakeven_trades += 1
        self.trade_history.append(record)
        if trade_uid:
            self._records_by_trade_uid[trade_uid] = record
        if position_id:
            if str((extra or {}).get("action", "CLOSE_ALL")).upper() == "CLOSE_PARTIAL":
                if isinstance((extra or {}).get("position_snapshot"), dict):
                    self._open_positions_by_id[position_id] = record
            else:
                self._open_positions_by_id.pop(position_id, None)
                self._closed_positions_by_id[position_id] = record

        logger.info(
            "💰 [PAPER_TRADE_SETTLED] symbol=%s side=%s entry=%.6f exit=%.6f qty=%.4f pnl=%.4f fee=%.4f bal=%.2f peak=%.2f dd=%.2f%% max_dd=%.2f%% reason=%s",
            symbol, side, entry_price, exit_price, qty, net_pnl, close_fee,
            self.current_balance, self.peak_balance, current_dd * 100, self.max_drawdown_pct * 100, reason,
        )
        return record

    def on_open(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        qty: float,
        open_fee: float,
        reason: str,
        extra: Optional[Dict[str, Any]] = None,
        position_id: Optional[str] = None,
        trade_uid: Optional[str] = None,
        event_id: Optional[str] = None,
        position_uid: Optional[str] = None,
        transaction_id: Optional[str] = None,
        flip_transaction_id: Optional[str] = None,
        wave_id: Optional[str] = None,
        re_entry_count_in_wave: Optional[int] = None,
        execution_status: str = "CONFIRMED",
    ) -> PaperTradeRecord:
        """開倉成交結算：即時扣除開倉手續費（手動=自動共用）。

        開倉費於成交瞬間從 current_balance 扣除並累加 total_realized_pnl，
        確保看板餘額與下次開倉 98% 可用餘額計算即時反映成本。
        realized_pnl 欄位記為 -open_fee（當筆淨損益），balance_after 為扣費後餘額。
        """
        if trade_uid and trade_uid in self._records_by_trade_uid:
            return self._records_by_trade_uid[trade_uid]

        fee = float(open_fee)
        net_pnl = -fee
        next_balance = self.current_balance + net_pnl
        next_peak = max(self.peak_balance, next_balance)

        current_dd = (
            (next_peak - next_balance) / next_peak
            if next_peak > 0
            else 0.0
        )
        next_max_drawdown = max(self.max_drawdown_pct, current_dd)

        now = datetime.now(timezone.utc)
        record = PaperTradeRecord(
            timestamp=int(now.timestamp() * 1000),
            datetime=now.isoformat(),
            symbol=symbol,
            side=side,
            entry_price=round(entry_price, 6),
            exit_price=round(entry_price, 6),
            qty=round(qty, 4),
            realized_pnl=round(net_pnl, 4),
            balance_after=round(next_balance, 4),
            peak_balance=round(next_peak, 4),
            drawdown_pct=round(current_dd * 100, 2),
            max_drawdown_pct=round(next_max_drawdown * 100, 2),
            reason=reason,
            record_type="OPEN",
            extra=extra or {},
            position_id=position_id,
            trade_uid=trade_uid,
            event_id=event_id or uuid.uuid4().hex,
            position_uid=position_uid or position_id,
            transaction_id=transaction_id,
            flip_transaction_id=flip_transaction_id,
            net_roi=0.0,
            wave_id=wave_id,
            re_entry_count_in_wave=re_entry_count_in_wave,
            execution_status=execution_status,
        )
        self._append_to_jsonl(record)

        self.total_realized_pnl += net_pnl
        self.current_balance = next_balance
        self.peak_balance = next_peak
        self.max_drawdown_pct = next_max_drawdown
        self.trade_history.append(record)
        if trade_uid:
            self._records_by_trade_uid[trade_uid] = record
        if position_id:
            self._open_positions_by_id[position_id] = record
            self._closed_positions_by_id.pop(position_id, None)

        logger.info(
            "📈 [PAPER_OPEN_SETTLED] symbol=%s side=%s entry=%.6f qty=%.4f open_fee=%.4f bal=%.2f reason=%s",
            symbol, side, entry_price, qty, fee, self.current_balance, reason,
        )
        return record

    def _append_to_jsonl(self, record: PaperTradeRecord) -> None:
        """Append trade settlement record to JSONL log file."""
        target_path = os.path.abspath(self.log_file_path)
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        with open(target_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def get_open_position_records(self, symbol: Optional[str] = None) -> List[PaperTradeRecord]:
        records = list(self._open_positions_by_id.values())
        if symbol is None:
            return records
        return [record for record in records if record.symbol == symbol]

    def get_closed_position_record(self, position_id: str) -> Optional[PaperTradeRecord]:
        return self._closed_positions_by_id.get(str(position_id))

    def get_summary(self) -> Dict[str, Any]:
        """Return a structured performance summary dictionary."""
        win_rate = (self.winning_trades / self.total_trades * 100.0) if self.total_trades > 0 else 0.0
        return {
            "initial_balance": round(self.initial_balance, 2),
            "current_balance": round(self.current_balance, 2),
            "peak_balance": round(self.peak_balance, 2),
            "max_drawdown_pct": round(self.max_drawdown_pct * 100, 2),
            "total_trades": self.total_trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "breakeven_trades": self.breakeven_trades,
            "win_rate_pct": round(win_rate, 2),
            "total_realized_pnl": round(self.total_realized_pnl, 4),
        }
