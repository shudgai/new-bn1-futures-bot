import asyncio
import hashlib
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.engine import TradingEngine
from core.paper_account import PaperAccount
from core.services.symbol_runner import _run_wait_authorities
from core.testnet_account import BinanceTestnetAccount
from core.services.wait_entry_authority import WaitEntryAuthority


@pytest.fixture(autouse=True)
def enable_wait_test_submissions(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    monkeypatch.setattr(config, "ENTRY_SUBMISSION_ENABLED", True)
    monkeypatch.setattr(config, "CLOSE_ONLY_MODE", False)


class _Account:
    def __init__(self):
        self.positions = {}
        self.pending_limit_orders = {}
        self.closing_lock = set()
        self.calls = []
        self.logs = []

    def get_wallet_balance(self):
        return 200.0

    def get_available_balance(self):
        return 180.0

    def log(self, message, level):
        self.logs.append((message, level))

    async def open_position(self, **kwargs):
        self.calls.append(kwargs)
        self.positions[kwargs["symbol"]] = {
            "side": kwargs["side"],
            "qty": 1.0,
        }
        return True


def _engine(authority):
    engine = TradingEngine.__new__(TradingEngine)
    account = object.__new__(PaperAccount)
    account.positions = {}
    account.pending_limit_orders = {}
    account.closing_lock = set()
    account.calls = []
    account.logs = []
    account.get_wallet_balance = lambda: 200.0
    account.get_available_balance = lambda: 180.0
    account.log = lambda message, level: account.logs.append((message, level))

    async def open_position(**kwargs):
        account.calls.append(kwargs)
        account.positions[kwargs["symbol"]] = {
            "side": kwargs["side"],
            "qty": 1.0,
        }
        return True

    account.open_position = open_position
    engine.account = account
    engine.wait_entry_authority = authority
    engine.symbol_rotation = SimpleNamespace(
        get_dynamic_leverage=lambda _symbol, _score: 5,
    )
    return engine


def test_wait_entry_can_pass_trading_disabled_only_for_paper_account(
    tmp_path, monkeypatch,
):
    from core import config

    monkeypatch.setattr(config, "TRADING_ENABLED", False)
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    monkeypatch.setattr(config, "ENTRY_SUBMISSION_ENABLED", True)
    engine = _engine(WaitEntryAuthority(tmp_path / "wait.json"))

    result = asyncio.run(engine.execute_dual_tf_entry(
        symbol="NOT_ALLOWED/USDT",
        frame=pd.DataFrame(),
        price=100.0,
        side="LONG",
        mode_name="WAIT_LIVE_BIG_TRIGGER",
        meta_dict={"entry_authority": "WAIT"},
        entry_mode="CHANNEL_SWING",
    ))

    assert result is False
    assert any("ENTRY_SYMBOL_BLOCK" in message for message, _ in engine.account.logs)


def test_wait_entry_is_rejected_when_paper_mode_is_disabled(tmp_path, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "PAPER_TRADING", False)
    monkeypatch.setattr(config, "ENTRY_SUBMISSION_ENABLED", True)
    engine = _engine(WaitEntryAuthority(tmp_path / "wait.json"))

    result = asyncio.run(engine.execute_dual_tf_entry(
        symbol="LOBSTER/USDT",
        frame=pd.DataFrame(),
        price=100.0,
        side="LONG",
        mode_name="WAIT_LIVE_BIG_TRIGGER",
        meta_dict={"entry_authority": "WAIT"},
        entry_mode="CHANNEL_SWING",
    ))

    assert result is False
    assert engine.account.logs[-1][0].startswith(
        "WAIT_ENTRY_BLOCKED_NON_LIVE_ACCOUNT_REQUIRED",
    )


def test_wait_entry_is_rejected_for_live_mainnet_account(tmp_path, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "PAPER_TRADING", False)
    monkeypatch.setattr(config, "USE_DEMO_TRADING", False)
    monkeypatch.setattr(config, "ENTRY_SUBMISSION_ENABLED", True)
    engine = _engine(WaitEntryAuthority(tmp_path / "wait.json"))
    live_account = object.__new__(BinanceTestnetAccount)
    live_account.logs = []
    live_account.log = lambda message, level: live_account.logs.append(
        (message, level),
    )
    engine.account = live_account

    result = asyncio.run(engine.execute_dual_tf_entry(
        symbol="LOBSTER/USDT",
        frame=pd.DataFrame(),
        price=100.0,
        side="LONG",
        mode_name="WAIT_LIVE_BIG_TRIGGER",
        meta_dict={"entry_authority": "WAIT"},
        entry_mode="CHANNEL_SWING",
    ))

    assert result is False
    assert engine.account.logs[-1][0].startswith(
        "WAIT_ENTRY_BLOCKED_NON_LIVE_ACCOUNT_REQUIRED",
    )


def _valid_market_frame(side):
    if side == "LONG":
        middles = range(88, 103)
        ma5 = [87.0 + index for index in range(12)] + [99.0, 101.0, 103.0]
        ma15 = [88.0 + index for index in range(12)] + [100.0, 102.0, 102.0]
        upper_offset, lower_offset = 6.0, 2.0
    else:
        middles = range(114, 99, -1)
        ma5 = [113.0 - index for index in range(12)] + [101.0, 100.0, 99.0]
        ma15 = [114.0 - index for index in range(12)] + [103.0, 102.0, 101.0]
        upper_offset, lower_offset = 0.5, 8.0
    frame = pd.DataFrame([
        {
            "timestamp": (index + 1) * 60_000,
            "open": 100.0,
            "high": 104.0,
            "low": 96.0,
            "close": float(middle) + 0.5,
            "atr": 2.0,
            "ma5": ma5[index],
            "ma15": ma15[index],
            "kc_middle": float(middle),
            "kc_upper": float(middle) + upper_offset,
            "kc_lower": float(middle) - lower_offset,
            "is_closed": True,
        }
        for index, middle in enumerate(middles)
    ])
    frame.attrs["timeframe_ms"] = 60_000
    return frame


def _claimed_trigger(authority, symbol="CAP/USDT", side="LONG"):
    first = {
        "timestamp": 60_000, "open": 100.0, "high": 100.5, "low": 99.5,
        "close": 100.0, "atr": 2.0, "is_closed": True,
        "ma5": 100.2 if side == "LONG" else 99.8, "ma15": 100.0,
    }
    setup = {
        "timestamp": 120_000, "open": 100.0,
        "high": max(100.2, 100.5 if side == "SHORT" else 100.2), "low": 99.4,
        "close": 99.6 if side == "LONG" else 100.4, "atr": 2.0,
        "ma5": 100.5 if side == "LONG" else 99.5, "ma15": 100.0,
        "is_closed": True,
    }
    live = {
        "timestamp": 180_000, "open": 100.0,
        "high": 101.2 if side == "LONG" else 100.2,
        "low": 99.8 if side == "LONG" else 98.8,
        "close": 100.2, "atr": 2.0, "is_closed": False,
    }
    authority.observe(
        symbol, [first], {**first, "timestamp": 120_000, "is_closed": False},
        100.0, quote_fresh=True, position_open=False,
        authoritative_position_state=True,
    )
    candidate = authority.observe(
        symbol, [first, setup], live, 101.0 if side == "LONG" else 99.0,
        quote_fresh=True, position_open=False,
        authoritative_position_state=True,
    )
    assert candidate["status"] == "TRIGGER_AVAILABLE"
    assert authority.claim(candidate["trigger_id"])
    client_order_id = "WAIT" + candidate["trigger_id"][:32]
    assert authority.bind_order_identity(candidate["trigger_id"], client_order_id)
    candidate["client_order_id"] = client_order_id
    return candidate


@pytest.mark.parametrize("failure", ["error", "cancel"])
@pytest.mark.parametrize("symbol", ["龙虾/USDT", "CAP/USDT"])
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_uncertain_wait_submission_stays_quarantined(tmp_path, failure, symbol, side):
    from core.services.symbol_runner import _reconcile_wait_claims, _submit_claimed_authority

    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    trigger = _claimed_trigger(authority, symbol=symbol, side=side)
    trigger_id = trigger["trigger_id"]
    trigger["quote"] = 101.0 if side == "LONG" else 99.0
    if failure == "error":
        async def unknown(**kwargs):
            raise RuntimeError("unknown account outcome")
        engine.account.open_position = unknown
    else:
        async def cancelled(**kwargs):
            raise asyncio.CancelledError()
        engine.execute_dual_tf_entry = cancelled

    async def submit_and_reconcile():
        with pytest.raises(RuntimeError if failure == "error" else asyncio.CancelledError):
            await _submit_claimed_authority(
                engine, symbol, _valid_market_frame(side), trigger,
                authority_kind="WAIT", client_order_id=trigger["client_order_id"],
                metadata={
                    "wait_trigger": trigger,
                    "wait_trigger_id": trigger_id,
                    "wait_client_order_id": trigger["client_order_id"],
                },
            )
        assert authority._data["claims"][trigger_id]["status"] == "UNKNOWN"
        await _reconcile_wait_claims(engine, symbol)
        assert authority._data["claims"][trigger_id]["status"] == "UNKNOWN"
        restored = WaitEntryAuthority(tmp_path / "wait.json")
        assert restored._data["claims"][trigger_id]["status"] == "UNKNOWN"

    asyncio.run(submit_and_reconcile())


@pytest.mark.parametrize("matched", [False, True])
def test_unknown_submission_requires_matching_position_and_reconciled_order(tmp_path, matched):
    from core.services.symbol_runner import _reconcile_wait_claims, _submit_claimed_authority

    symbol = "CAP/USDT"
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    trigger = _claimed_trigger(authority, symbol=symbol)
    trigger["quote"] = 101.0
    trigger_id = trigger["trigger_id"]

    async def unknown(**kwargs):
        engine.account.positions[symbol] = {
            "side": "LONG", "qty": 1.0,
            "entry_authority_claim_id": trigger_id if matched else "other",
            "position_uuid": authority.position_uuid_for_trigger(trigger_id),
        }
        engine.account._paper_entry_in_progress = {symbol}
        raise RuntimeError("outcome unknown")

    engine.account.open_position = unknown

    async def submit_and_reconcile():
        with pytest.raises(RuntimeError, match="OUTCOME_UNKNOWN"):
            await _submit_claimed_authority(
                engine, symbol, _valid_market_frame("LONG"), trigger,
                authority_kind="WAIT", client_order_id=trigger["client_order_id"],
                metadata={
                    "wait_trigger": trigger,
                    "wait_trigger_id": trigger_id,
                    "wait_client_order_id": trigger["client_order_id"],
                },
            )
        claim = authority._data["claims"][trigger_id]
        assert claim["status"] == "UNKNOWN"
        assert claim["filled_qty"] == (1.0 if matched else 0.0)
        await _reconcile_wait_claims(engine, symbol)
        assert claim["status"] == "UNKNOWN"

    asyncio.run(submit_and_reconcile())


def test_confirmed_wait_fill_is_written_to_step4_ledgers(tmp_path):
    from core.models.paper_account_tracker import PaperAccountTracker
    from core.models.trading_types import PositionStateMachine, PositionStatus
    from core.services.symbol_runner import _submit_claimed_authority

    symbol = "龙虾/USDT"
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    engine.persist_state = False
    engine._step4_state_machines = {
        symbol: PositionStateMachine(symbol=symbol, cooldown_bars_config=0),
    }
    tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False,
    )
    engine._paper_tracker = tracker
    trigger = _claimed_trigger(authority, symbol=symbol, side="SHORT")
    trigger_id = trigger["trigger_id"]
    engine.account.execute_dual_tf_entry = None

    async def execute_dual_tf_entry(**kwargs):
        metadata = kwargs["meta_dict"]
        engine.account.positions[symbol] = {
            **metadata,
            "symbol": symbol,
            "side": "SHORT",
            "qty": 1.0,
            "entry_price": 99.0,
            "mark_price": 99.0,
            "leverage": 5.0,
            "margin": 19.8,
            "open_timestamp": 180_000 / 1000,
            "reason": "WAIT_LIVE_BIG_TRIGGER_SHORT",
            "entry_authority": "WAIT",
            "sl": 0.0,
            "tp": 0.0,
        }
        return True

    engine.execute_dual_tf_entry = execute_dual_tf_entry
    opened = asyncio.run(_submit_claimed_authority(
        engine, symbol, _valid_market_frame("SHORT"), trigger,
        authority_kind="WAIT", client_order_id=trigger["client_order_id"],
        metadata={
            "wait_trigger": trigger,
            "wait_trigger_id": trigger_id,
            "wait_client_order_id": trigger["client_order_id"],
        },
    ))

    state_machine = engine._step4_state_machines[symbol]
    records = tracker.get_open_position_records(symbol)
    assert opened is True
    assert authority.claim_snapshot(trigger_id)["status"] == "CONSUMED"
    assert state_machine.status == PositionStatus.OPEN
    assert state_machine.position_uid == authority.position_uuid_for_trigger(trigger_id)
    assert len(records) == 1
    assert records[0].position_id == state_machine.position_uid


def test_startup_recovers_only_wait_claim_confirmed_account_position(tmp_path):
    from core.models.paper_account_tracker import PaperAccountTracker
    from core.models.trading_types import PositionStateMachine, PositionStatus
    from core.services.symbol_runner import _sync_confirmed_wait_position

    symbol = "龙虾/USDT"
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    trigger = _claimed_trigger(authority, symbol=symbol, side="SHORT")
    trigger_id = trigger["trigger_id"]
    position_uid = authority.position_uuid_for_trigger(trigger_id)
    assert authority.resolve(
        trigger_id, filled_qty=2.0, position_present=True,
        outcome="FILLED", remaining_reconciled=True,
    ) == "CONSUMED"

    account = object.__new__(PaperAccount)
    account.positions = {
        symbol: {
            "symbol": symbol,
            "side": "SHORT",
            "qty": 2.0,
            "entry_price": 99.0,
            "mark_price": 98.5,
            "leverage": 5.0,
            "margin": 39.6,
            "open_timestamp": 180.0,
            "reason": "WAIT_LIVE_BIG_TRIGGER_SHORT",
            "entry_authority": "WAIT",
            "entry_authority_claim_id": trigger_id,
            "entry_client_order_id": trigger["client_order_id"],
            "position_uuid": position_uid,
            "sl": 0.0,
            "tp": 0.0,
        },
    }
    account.save_state = lambda: None
    tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "recovery_trades.jsonl"), auto_resume=False,
    )
    state_machine = PositionStateMachine(symbol=symbol, cooldown_bars_config=0)
    engine = SimpleNamespace(account=account, wait_entry_authority=authority)

    recovered = _sync_confirmed_wait_position(
        state_machine, tracker, engine, symbol, persist=False,
    )

    assert recovered is True
    assert state_machine.status == PositionStatus.OPEN
    assert state_machine.position_uid == position_uid
    assert account.positions[symbol]["position_id"] == position_uid
    assert len(tracker.get_open_position_records(symbol)) == 1


def test_startup_does_not_recover_wait_position_with_quantity_mismatch(tmp_path):
    from core.models.paper_account_tracker import PaperAccountTracker
    from core.models.trading_types import PositionStateMachine
    from core.services.symbol_runner import _sync_confirmed_wait_position

    symbol = "龙虾/USDT"
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    trigger = _claimed_trigger(authority, symbol=symbol, side="SHORT")
    trigger_id = trigger["trigger_id"]
    assert authority.resolve(
        trigger_id, filled_qty=2.0, position_present=True,
        outcome="FILLED", remaining_reconciled=True,
    ) == "CONSUMED"

    account = object.__new__(PaperAccount)
    account.positions = {
        symbol: {
            "symbol": symbol, "side": "SHORT", "qty": 3.0,
            "entry_price": 99.0, "entry_authority": "WAIT",
            "entry_authority_claim_id": trigger_id,
            "entry_client_order_id": trigger["client_order_id"],
            "position_uuid": authority.position_uuid_for_trigger(trigger_id),
        },
    }
    tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "mismatch_trades.jsonl"), auto_resume=False,
    )
    state_machine = PositionStateMachine(symbol=symbol, cooldown_bars_config=0)
    engine = SimpleNamespace(account=account, wait_entry_authority=authority)

    recovered = _sync_confirmed_wait_position(
        state_machine, tracker, engine, symbol, persist=False,
    )

    assert recovered is False
    assert tracker.get_open_position_records(symbol) == []
    assert state_machine.current_position is None


def test_wait_entry_uses_shared_submit_lock_and_8006_85_percent_cap(
    tmp_path, monkeypatch,
):
    from core import config
    monkeypatch.setattr(config, "PORT", 8006)
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    trigger = _claimed_trigger(authority)
    result = asyncio.run(engine.execute_dual_tf_entry(
        symbol="CAP/USDT",
        frame=_valid_market_frame("LONG"),
        price=101.0,
        side="LONG",
        mode_name="WAIT_LIVE_BIG_TRIGGER",
        meta_dict={
            "entry_authority": "WAIT",
            "wait_trigger": trigger,
            "wait_trigger_id": trigger["trigger_id"],
            "wait_client_order_id": trigger["client_order_id"],
            "entry_authority_claim_id": trigger["trigger_id"],
            "entry_client_order_id": trigger["client_order_id"],
            "position_uuid": authority.position_uuid_for_trigger(trigger["trigger_id"]),
        },
        entry_mode="CHANNEL_SWING",
    ))

    assert result is True, engine.account.logs
    assert engine.account.calls
    submitted = engine.account.calls[0]
    from core.config import TAKER_FEE_RATE
    expected_amount = min(
        200.0 * 0.85,
        (180.0 / (1.0 + 5.0 * TAKER_FEE_RATE)) * 0.95,
    )
    assert submitted["amount_usdt"] == pytest.approx(expected_amount)
    assert submitted["amount_usdt"] <= 200.0 * 0.85
    assert submitted["entry_context"]["source"] == "WAIT_1M"
    assert submitted["entry_context"]["entry_authority"] == "WAIT"
    assert submitted["entry_context"]["is_manual"] is False
    assert engine._account_entry_submit_lock is not None


@pytest.mark.parametrize(
    "symbol,side",
    [
        ("LOBSTER/USDT", "LONG"),
        ("LOBSTER/USDT", "SHORT"),
        ("CAP/USDT", "LONG"),
        ("CAP/USDT", "SHORT"),
    ],
)
def test_authority_entry_skips_strategy_only_gates(
    tmp_path, monkeypatch, symbol, side,
):
    import core.gates.ma5_ma15_cross_entry_gate as cross_gate
    import core.gates.trend_riding_strategy as trend_gate

    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    trigger = _claimed_trigger(authority, symbol=symbol, side=side)
    called = []
    monkeypatch.setattr(
        trend_gate,
        "can_open_position",
        lambda **_kwargs: called.append("trend") or (
            False, "BLOCKED_TEST_STRATEGY_GATE", {},
        ),
    )
    monkeypatch.setattr(
        cross_gate,
        "validate_ma5_ma15_cross_entry",
        lambda *_args: called.append("ma_cross") or (
            False, "BLOCKED_TEST_CROSS_GATE", {},
        ),
    )

    result = asyncio.run(engine.execute_dual_tf_entry(
        symbol=symbol,
        frame=_valid_market_frame(side),
        price=101.0 if side == "LONG" else 99.0,
        side=side,
        mode_name="WAIT_LIVE_BIG_TRIGGER",
        meta_dict={
            "entry_authority": "WAIT",
            "wait_trigger": trigger,
            "wait_trigger_id": trigger["trigger_id"],
            "wait_client_order_id": trigger["client_order_id"],
            "entry_authority_claim_id": trigger["trigger_id"],
            "entry_client_order_id": trigger["client_order_id"],
            "position_uuid": authority.position_uuid_for_trigger(
                trigger["trigger_id"],
            ),
        },
        entry_mode="CHANNEL_SWING",
    ))

    assert result is True
    assert engine.account.calls
    assert called == []


@pytest.mark.parametrize(
    "symbol,side",
    [
        ("LOBSTER/USDT", "LONG"),
        ("LOBSTER/USDT", "SHORT"),
        ("CAP/USDT", "LONG"),
        ("CAP/USDT", "SHORT"),
    ],
)
def test_runner_reaches_wait_order_authority_for_all_symbol_directions(
    tmp_path, monkeypatch, symbol, side,
):
    from core import config
    from core.models.trading_types import PositionStateMachine

    monkeypatch.setattr(config, "PAPER_TRADING", True)
    monkeypatch.setattr(PositionStateMachine, "load_from_file", classmethod(lambda cls, *_args, **_kwargs: None))
    authority = WaitEntryAuthority(tmp_path / f"wait_{symbol}_{side}.json")
    engine = _engine(authority)
    from core.models.paper_account_tracker import PaperAccountTracker
    engine.persist_state = False
    engine._paper_tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / f"paper_{symbol}_{side}.jsonl"),
        auto_resume=False,
    )
    engine._step4_state_machines = {}
    live_bar_id = int(time.time() * 1000 // 60_000) * 60_000
    baseline_bar_id = live_bar_id - 120_000
    setup_bar_id = live_bar_id - 60_000
    baseline = {
        "timestamp": baseline_bar_id, "open": 100.0, "high": 100.5,
        "low": 99.5, "close": 100.0, "atr": 2.0, "is_closed": True,
        "ma5": 100.2 if side == "LONG" else 99.8, "ma15": 100.0,
    }
    setup = {
        "timestamp": setup_bar_id, "open": 100.0,
        "high": 100.6 if side == "SHORT" else 100.2,
        "low": 99.8 if side == "SHORT" else 99.4,
        "close": 100.4 if side == "SHORT" else 99.6,
        "atr": 2.0, "is_closed": True,
        "ma5": 100.5 if side == "LONG" else 99.5, "ma15": 100.0,
    }
    live = {
        "timestamp": live_bar_id, "open": 100.0,
        "high": 100.2 if side == "SHORT" else 101.2,
        "low": 98.8 if side == "SHORT" else 99.8,
        "close": 100.0, "atr": 2.0, "is_closed": False,
        "ma5": setup["ma5"], "ma15": setup["ma15"],
    }
    assert authority.observe(
        symbol,
        [baseline],
        {**baseline, "timestamp": setup["timestamp"], "is_closed": False},
        100.0,
        quote_fresh=True,
        position_open=False,
        authoritative_position_state=True,
    )["status"] == "WAIT_BASELINE_ESTABLISHED"
    frame = pd.DataFrame([baseline, setup, live])
    frame.attrs.update({
        "entry_finality_verified": True,
        "timeframe_ms": 60_000,
    })
    submitted = []

    async def entry_boundary(_symbol, *, timeframe_ms):
        assert timeframe_ms == 60_000
        return frame

    async def execute_dual_tf_entry(**kwargs):
        submitted.append(kwargs)
        metadata = kwargs["meta_dict"]
        engine.account.positions[kwargs["symbol"]] = {
            **metadata,
            "symbol": kwargs["symbol"],
            "side": kwargs["side"],
            "qty": 1.0,
            "entry_price": kwargs["price"],
            "mark_price": kwargs["price"],
            "leverage": 5.0,
            "margin": kwargs["price"] / 5.0,
            "open_timestamp": time.time(),
            "reason": "WAIT_LIVE_BIG_TRIGGER",
            "entry_authority": "WAIT",
            "entry_client_order_id": metadata["entry_client_order_id"],
            "sl": 0.0,
            "tp": 0.0,
            "entry_authority_claim_id": metadata["entry_authority_claim_id"],
            "position_uuid": metadata["position_uuid"],
        }
        return True

    engine._entry_boundary_frame = entry_boundary
    engine._wait_quote_snapshot = lambda _symbol: {
        "price": 101.0 if side == "LONG" else 99.0,
        "observed_at": time.monotonic(),
    }
    engine.execute_dual_tf_entry = execute_dual_tf_entry

    result = asyncio.run(_run_wait_authorities(
        engine,
        symbol,
        frame,
        100.0,
        daily_halt=False,
        exit_only=False,
        position_was_open=False,
    ))

    assert result is True
    assert len(submitted) == 1
    assert submitted[0]["side"] == side
    assert submitted[0]["meta_dict"]["entry_authority"] == "WAIT"
    trigger_id = submitted[0]["meta_dict"]["wait_trigger_id"]
    assert authority._data["claims"][trigger_id]["status"] == "CONSUMED"


def test_wait_engine_rejects_mismatched_trigger_before_account_submit(tmp_path):
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    trigger = _claimed_trigger(authority, side="SHORT")

    with pytest.raises(ValueError, match="Invalid WAIT direct-entry authority"):
        asyncio.run(engine.execute_dual_tf_entry(
            symbol="CAP/USDT",
            frame=pd.DataFrame([{"timestamp": 120_000, "atr": 2.0}]),
            price=99.0,
            side="LONG",
            mode_name="WAIT_LIVE_BIG_TRIGGER",
            meta_dict={
                "entry_authority": "WAIT",
                "wait_trigger": trigger,
                "wait_trigger_id": trigger["trigger_id"],
                "wait_client_order_id": trigger["client_order_id"],
                "entry_authority_claim_id": trigger["trigger_id"],
                "entry_client_order_id": trigger["client_order_id"],
                "position_uuid": authority.position_uuid_for_trigger(trigger["trigger_id"]),
            },
            entry_mode="CHANNEL_SWING",
        ))

    assert engine.account.calls == []


def test_wait_engine_quarantines_other_unknown_claims_before_account_submit(tmp_path):
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    unknown = _claimed_trigger(authority, symbol="LOBSTER/USDT")
    assert authority.resolve(
        unknown["trigger_id"],
        filled_qty=0.0,
        position_present=False,
        outcome="UNKNOWN",
    ) == "UNKNOWN"
    trigger = _claimed_trigger(authority)

    result = asyncio.run(engine.execute_dual_tf_entry(
        symbol="CAP/USDT",
        frame=pd.DataFrame([{"timestamp": 120_000, "atr": 2.0}]),
        price=101.0,
        side="LONG",
        mode_name="WAIT_LIVE_BIG_TRIGGER",
        meta_dict={
            "entry_authority": "WAIT",
            "wait_trigger": trigger,
            "wait_trigger_id": trigger["trigger_id"],
            "wait_client_order_id": trigger["client_order_id"],
            "entry_authority_claim_id": trigger["trigger_id"],
            "entry_client_order_id": trigger["client_order_id"],
            "position_uuid": authority.position_uuid_for_trigger(
                trigger["trigger_id"],
            ),
        },
        entry_mode="CHANNEL_SWING",
    ))

    assert result is False
    assert engine.account.calls == []
    assert any(
        "ENTRY_AUTHORITY_BLOCK" in message
        for message, _level in engine.account.logs
    )


def test_kc2bar_engine_entry_uses_durable_claim_and_8006_85_percent_cap(
    tmp_path, monkeypatch,
):
    from core import config
    monkeypatch.setattr(config, "PORT", 8006)
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    engine = _engine(authority)
    signal = {
        "side": "LONG",
        "type": "KC_2BAR_CONFIRM_LONG",
        "entry_phase": "KC_2BAR_CLOSED_CONFIRM",
        "breakout_bar_id": 120_000,
        "pair_confirmation_bar_id": 180_000,
        "confirmation_bar_id": 240_000,
        "entry_atr": 2.0,
    }
    claim_id = hashlib.sha256(
        b"KC2BAR|CAP/USDT|LONG|120000|180000|240000",
    ).hexdigest()
    client_order_id = "KC2BAR" + claim_id[:30]
    assert authority.claim_external(
        claim_id,
        symbol="CAP/USDT",
        side="LONG",
        authority="KC2BAR",
        live_bar_id=240_000,
        setup_bar_id=120_000,
        client_order_id=client_order_id,
    )
    signal.update({
        "action": "ENTER",
        "price": 101.0,
    })
    result = asyncio.run(engine.execute_dual_tf_entry(
        symbol="CAP/USDT",
        frame=_valid_market_frame("LONG"),
        price=101.0,
        side="LONG",
        mode_name=signal["type"],
        meta_dict={
            "entry_authority": "KC2BAR",
            "kc2bar_signal": signal,
            "kc2bar_signal_id": claim_id,
            "entry_authority_claim_id": claim_id,
            "entry_client_order_id": client_order_id,
            "position_uuid": authority.position_uuid_for_trigger(claim_id),
        },
        entry_mode="CHANNEL_SWING",
    ))

    assert result is True, engine.account.logs
    submitted = engine.account.calls[0]
    from core.config import TAKER_FEE_RATE
    expected_amount = min(
        200.0 * 0.85,
        (180.0 / (1.0 + 5.0 * TAKER_FEE_RATE)) * 0.95,
    )
    assert submitted["amount_usdt"] == pytest.approx(expected_amount)
    assert submitted["amount_usdt"] <= 200.0 * 0.85
    assert submitted["entry_context"]["source"] == "KC2BAR_1M"
    assert submitted["entry_context"]["entry_authority"] == "KC2BAR"
