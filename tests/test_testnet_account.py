import pytest
import ccxt.async_support as ccxt
import pandas as pd
from unittest.mock import AsyncMock

import core.testnet_account as testnet_module
from core.gates.central_entry_gate import CentralEntryGate, GateCheckResult
from core.testnet_account import BinanceTestnetAccount


async def asyncio_sleep_stub(*_args, **_kwargs):
    return None


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _account_transport_policy(monkeypatch):
    """Isolate account transport from strategy authorization tested separately."""
    from core.services import entry_contract, entry_firewall, math_execution_gate
    from core.services import post_exit_reentry_guard
    from core.gates import direction_master_lock

    monkeypatch.setattr("core.config.TRADING_ENABLED", True)
    monkeypatch.setattr("core.config.DRY_RUN", False)
    monkeypatch.setattr("core.config.PAPER_TRADING", False)
    monkeypatch.setattr("core.config.ENTRY_SUBMISSION_ENABLED", True)
    monkeypatch.setattr("core.config.CLOSE_ONLY_MODE", False)
    original_gates = (
        (
            math_execution_gate, "validate_entry_at_execution",
            math_execution_gate.validate_entry_at_execution,
        ),
        (
            entry_firewall, "validate_account_entry",
            entry_firewall.validate_account_entry,
        ),
        (
            entry_firewall, "require_ma5_ma15_entry_gates",
            entry_firewall.require_ma5_ma15_entry_gates,
        ),
        (
            entry_contract, "enforce_final_order_wick_gate",
            entry_contract.enforce_final_order_wick_gate,
        ),
        (
            entry_contract, "automatic_entry_kc_structure_problem",
            entry_contract.automatic_entry_kc_structure_problem,
        ),
        (
            post_exit_reentry_guard, "post_exit_reentry_problem",
            post_exit_reentry_guard.post_exit_reentry_problem,
        ),
        (
            entry_contract, "post_close_reentry_problem",
            entry_contract.post_close_reentry_problem,
        ),
        (
            direction_master_lock, "extract_direction_metrics_from_frame",
            direction_master_lock.extract_direction_metrics_from_frame,
        ),
    )
    monkeypatch.setattr(
        "core.services.math_execution_gate.validate_entry_at_execution",
        AsyncMock(return_value=(True, "TEST_ACCOUNT_TRANSPORT_AUTHORIZED")),
    )
    monkeypatch.setattr(
        "core.services.entry_firewall.validate_account_entry",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        "core.services.entry_firewall.require_ma5_ma15_entry_gates",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "core.services.entry_contract.enforce_final_order_wick_gate",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "core.services.entry_contract.automatic_entry_kc_structure_problem",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "core.services.post_exit_reentry_guard.post_exit_reentry_problem",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "core.services.entry_contract.post_close_reentry_problem",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "core.gates.direction_master_lock.extract_direction_metrics_from_frame",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        CentralEntryGate,
        "verify_and_authorize",
        classmethod(
            lambda cls, **kwargs: GateCheckResult(
                True, "TEST_ACCOUNT_TRANSPORT_AUTHORIZED",
                str(kwargs.get("signal_id") or "TEST"),
            )
        ),
    )
    monkeypatch.setattr(
        BinanceTestnetAccount, "credentials_configured", staticmethod(lambda: True),
    )
    return original_gates


async def _open_account_transport(account, *args, **kwargs):
    """Direct account tests exercise execution, not strategy authorization."""
    context = dict(kwargs.get("entry_context") or {})
    side = str(kwargs.get("side") or (args[1] if len(args) > 1 else "")).upper()
    open_price = 99.0 if side == "LONG" else 101.0
    frame = pd.DataFrame([
        {"open": open_price, "high": 101.0, "low": 99.0, "close": 100.0},
        {"open": open_price, "high": 101.0, "low": 99.0, "close": 100.0},
    ])
    context.setdefault("frame", frame)
    context.setdefault("entry_gate_frame", frame)
    kwargs["entry_context"] = context
    return await account.open_position(*args, **kwargs)


class FakeTestnetExchange:
    def __init__(self):
        self.positions = []
        self.orders = []
        self.cancelled = []
        self.leverage = None

    async def load_markets(self):
        return {}

    async def fapiPrivateV2GetBalance(self):
        return [{"asset": "USDT", "balance": "1000", "availableBalance": "900"}]

    async def fapiPrivateV2GetPositionRisk(self):
        return list(self.positions)

    def amount_to_precision(self, symbol, amount):
        return str(round(float(amount), 3))

    def price_to_precision(self, symbol, price):
        return str(round(float(price), 4))

    def market(self, symbol):
        lot = {
            "minQty": "0.001", "maxQty": "100000", "stepSize": "0.001",
        }
        return {
            "symbol": symbol, "linear": True, "contractSize": 1,
            "info": {"filters": [
                {"filterType": "LOT_SIZE", **lot},
                {"filterType": "MARKET_LOT_SIZE", **lot},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ]},
        }

    async def set_leverage(self, leverage, symbol):
        self.leverage = (symbol, leverage)

    async def create_order(self, symbol, order_type, side, qty, price=None, params=None):
        order = {
            "id": str(len(self.orders) + 1),
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": qty,
            "params": params or {},
        }
        self.orders.append(order)
        if str(order_type).lower() == "market" and not (params or {}).get("reduceOnly"):
            signed_qty = qty if side == "buy" else -qty
            self.positions = [{
                "symbol": symbol.replace("/", ""),
                "positionAmt": str(signed_qty),
                "entryPrice": "100",
                "markPrice": "100",
                "leverage": str(self.leverage[1]),
                "unRealizedProfit": "0",
            }]
            order["average"] = 100.0
            order.update(status="closed", filled=float(qty), remaining=0.0)
        elif (params or {}).get("reduceOnly"):
            if self.positions:
                pos = dict(self.positions[0])
                current_amt = float(pos["positionAmt"])
                reduce_amt = qty if side == "sell" else -qty
                new_amt = current_amt - reduce_amt
                if abs(new_amt) < 1e-4:
                    self.positions = []
                else:
                    pos["positionAmt"] = str(new_amt)
                    self.positions = [pos]
            else:
                self.positions = []
            order["average"] = 101.0
            order.update(status="closed", filled=float(qty), remaining=0.0)
        return order

    async def fetch_order(self, order_id, _symbol):
        return next(order for order in self.orders if order["id"] == str(order_id))

    async def fetch_open_orders(self, _symbol):
        return []

    async def request(self, path, api, method, params):
        if path == "openAlgoOrders" and method == "GET":
            return []
        if method == "DELETE":
            self.cancelled.append(params["symbol"])
            return {}
        order = {
            "id": str(len(self.orders) + 1),
            "symbol": params["symbol"],
            "type": params["type"],
            "side": params["side"].lower(),
            "amount": float(params["quantity"]),
            "params": params,
        }
        self.orders.append(order)
        return {"algoId": order["id"]}

    async def cancel_all_orders(self, symbol):
        self.cancelled.append(symbol)


@pytest.mark.anyio
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
async def test_new_fill_loss_policy_survives_refresh_and_restart(side, tmp_path, monkeypatch):
    from core.services.exits.hard_stop_service import NEW_POSITION_LOSS_POLICY

    state_file = str(tmp_path / "policy.json")
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange, state_file=state_file)
    await account.initialize()
    opened = await _open_account_transport(
        account,
        "DOGE/USDT", side, 100.0, 50.0,
        95.0 if side == "LONG" else 105.0,
        110.0 if side == "LONG" else 90.0,
        "TEST_NEW_FILL_POLICY", atr=1.0, leverage=5, signal_score=88,
    )
    assert opened, account.logs
    assert account.positions["DOGE/USDT"]["position_loss_policy"] == NEW_POSITION_LOSS_POLICY
    assert account.position_meta["DOGE/USDT"]["position_loss_policy"] == NEW_POSITION_LOSS_POLICY
    account.save_state()
    restored = BinanceTestnetAccount(exchange, state_file=state_file)
    await restored.initialize()
    assert restored.positions["DOGE/USDT"]["position_loss_policy"] == NEW_POSITION_LOSS_POLICY


@pytest.mark.anyio
async def test_testnet_account_places_entry_stop_and_take_profit(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", False)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", True)
    monkeypatch.setattr(testnet_module, "MAX_POSITION_MARGIN_LOSS_RATIO", 0.10)
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)

    await account.initialize()
    success = await _open_account_transport(
        account,
        "DOGE/USDT",
        "LONG",
        100.0,
        50.0,
        95.0,
        110.0,
        "Fast_Keltner_SuperTrend",
        atr=1.0,
        leverage=5,
        signal_score=100,
    )

    assert success is True
    assert account.balance == 1000.0
    assert account.available_balance == 900.0
    assert "DOGE/USDT" in account.positions
    assert [order["type"] for order in exchange.orders] == [
        "market", "TAKE_PROFIT_MARKET",
    ]
    assert exchange.orders[1]["params"]["reduceOnly"] == "true"


@pytest.mark.anyio
async def test_disabled_exchange_initial_stop_waits_until_local_max_loss(
    tmp_path, monkeypatch
):
    """A single-position loss limit must not close the position."""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", False)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", False)
    monkeypatch.setattr(testnet_module, "ENABLE_TRAILING_STOP", False)
    monkeypatch.setattr(testnet_module, "MAX_ACCEPTABLE_LOSS_PCT", -0.02)
    monkeypatch.setattr(testnet_module, "MAX_POSITION_MARGIN_LOSS_RATIO", 0.0)
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)

    await account.initialize()
    success = await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 99.5, 103.0,
        "MA5_Reversal_LONG", atr=1.0, leverage=5, signal_score=88,
    )

    assert success is True
    assert [order["type"] for order in exchange.orders] == [
        "market", "TAKE_PROFIT_MARKET",
    ]
    assert account.position_meta["DOGE/USDT"]["sl"] == 0.0

    close_reasons = []

    async def record_close(_symbol, _price, reason):
        close_reasons.append(reason)
        return True

    monkeypatch.setattr(account, "close_position", record_close)

    exchange.positions[0]["markPrice"] = "99.0"
    exchange.positions[0]["unRealizedProfit"] = "-10"
    account.last_sync_at = 0
    await account.update_positions({"DOGE/USDT": 99.0})
    assert close_reasons == []

    exchange.positions[0]["markPrice"] = "97.5"
    exchange.positions[0]["unRealizedProfit"] = "-25"
    account.last_sync_at = 0
    await account.update_positions({"DOGE/USDT": 97.5})
    assert close_reasons == []


@pytest.mark.anyio
async def test_dynamic_margin_loss_guard_scales_with_actual_margin(
    tmp_path, monkeypatch
):
    """50U 保證金的10%風險上限為5U，5倍槓桿約在價格逆向2%時觸發。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", False)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", False)
    monkeypatch.setattr(testnet_module, "ENABLE_TRAILING_STOP", False)
    monkeypatch.setattr(testnet_module, "MAX_ACCEPTABLE_LOSS_PCT", -0.03)
    monkeypatch.setattr(testnet_module, "MAX_POSITION_MARGIN_LOSS_RATIO", 0.10)
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)

    await account.initialize()
    success = await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 95.0, 110.0,
        "MA5_Reversal_LONG", atr=1.0, leverage=5, signal_score=88,
    )
    assert success is True

    close_reasons = []

    async def record_close(_symbol, _price, reason):
        close_reasons.append(reason)
        return True

    monkeypatch.setattr(account, "close_position", record_close)

    exchange.positions[0]["markPrice"] = "98.5"
    exchange.positions[0]["unRealizedProfit"] = "-3.75"
    account.last_sync_at = 0
    await account.update_positions({"DOGE/USDT": 98.5})
    assert close_reasons == []

    exchange.positions[0]["markPrice"] = "97.9"
    exchange.positions[0]["unRealizedProfit"] = "-5.25"
    account.last_sync_at = 0
    await account.update_positions({"DOGE/USDT": 97.9})
    assert close_reasons == []


@pytest.mark.anyio
async def test_initialize_restores_exchange_stop_for_position_opened_in_local_mode(
    tmp_path, monkeypatch
):
    """切回交易所硬停損後重啟，舊持倉不可因只留本地 SL 而變成裸倉。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", True)
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", False)
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    exchange.positions = [{
        "symbol": "DOGEUSDT",
        "positionAmt": "10",
        "entryPrice": "100",
        "markPrice": "100",
        "leverage": "5",
        "unRealizedProfit": "0",
    }]
    account = BinanceTestnetAccount(exchange)
    account.position_meta["DOGE/USDT"] = {
        "sl": 98.0,
        "tp": 104.0,
        "atr": 1.0,
    }

    await account.initialize()

    restored = [
        order for order in exchange.orders
        if order["type"] in ("STOP_MARKET", "TAKE_PROFIT_MARKET")
    ]
    assert restored == []
    assert not any("啟動保護遷移" in entry["text"] for entry in account.logs)


@pytest.mark.anyio
async def test_orphan_protection_keeps_take_profit_without_position_stop(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "POSITION_HARD_STOPS_ENABLED", False)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", True)
    monkeypatch.setattr(testnet_module, "DISABLE_STOP_LOSS", False)
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", False)
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "leverage": 5,
    }
    meta = {"atr": 1.0}

    await account._create_orphan_protection("DOGE/USDT", position, meta)

    assert [order["type"] for order in exchange.orders] == ["TAKE_PROFIT_MARKET"]
    assert meta["sl"] == 0.0



@pytest.mark.anyio
async def test_non_post_only_entry_executes_immediately_as_market(tmp_path, monkeypatch):
    """MA5 指定 post_only=False 時必須立即成交，不可留下 GTC 掛單。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", False)
    monkeypatch.setattr(
        BinanceTestnetAccount, "credentials_configured", staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    success = await account.place_limit_entry(
        "DOGE/USDT", "LONG", 100.0, amount_usdt=50.0, sl=98.0, tp=103.0,
        reason="MA5_Reversal_LONG", atr=1.0, leverage=5, signal_score=89,
        post_only=False,
        entry_context={"entry_mode": "MA5_REVERSAL", "source": "MANUAL"},
    )

    assert success is True
    assert exchange.orders[0]["type"] == "market"
    assert "DOGE/USDT" in account.positions
    assert account.pending_limit_orders == {}


@pytest.mark.anyio
async def test_testnet_account_manual_close_is_reduce_only(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 98.0, 103.0, "test", leverage=5
    )

    account.pending_limit_orders["DOGE/USDT"] = {"side": "LONG"}

    success = await account.close_position(
        "DOGE/USDT", 101.0, "手動平倉", is_manual=True,
    )

    assert success is True
    assert "DOGE/USDT" not in account.positions
    assert "DOGE/USDT" not in account.pending_limit_orders
    assert exchange.orders[-1]["params"]["reduceOnly"] is True
    assert "DOGE/USDT" in exchange.cancelled


@pytest.mark.anyio
async def test_emergency_close_uses_market_before_order_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(
        testnet_module,
        "entry_candle_exit_allowed",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        "core.services.math_execution_gate.validate_exit_at_execution",
        lambda *_args, **_kwargs: (True, "TEST_EMERGENCY_AUTHORIZED", {}),
    )
    monkeypatch.setattr(
        "core.services.exits.authorized_position_exit.UltimateExitGatekeeper.can_execute_exit",
        staticmethod(lambda *_args, **_kwargs: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    opened = await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 98.0, 103.0, "test", leverage=5,
    )
    assert opened is True

    events = []
    original_create_order = exchange.create_order
    original_cancel_all_orders = exchange.cancel_all_orders

    async def record_create_order(symbol, order_type, side, qty, price=None, params=None):
        if (params or {}).get("reduceOnly"):
            events.append(f"close:{order_type}")
        return await original_create_order(symbol, order_type, side, qty, price, params)

    async def record_cancel_all_orders(symbol):
        events.append("cancel")
        await original_cancel_all_orders(symbol)

    monkeypatch.setattr(exchange, "create_order", record_create_order)
    monkeypatch.setattr(exchange, "cancel_all_orders", record_cancel_all_orders)

    closed = await account.close_position(
        "DOGE/USDT", 90.0, "EXIT_BY_EXTREME_WATERFALL",
    )

    assert closed is True
    assert events[0] == "close:market"
    assert "cancel" in events[1:]
    assert exchange.orders[-1]["params"]["reduceOnly"] is True
    assert "DOGE/USDT" not in account.positions


@pytest.mark.anyio
async def test_failed_emergency_market_close_keeps_position_and_retries_quickly(
    tmp_path, monkeypatch,
):
    import time

    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(
        testnet_module,
        "entry_candle_exit_allowed",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        "core.services.math_execution_gate.validate_exit_at_execution",
        lambda *_args, **_kwargs: (True, "TEST_EMERGENCY_AUTHORIZED", {}),
    )
    monkeypatch.setattr(
        "core.services.exits.authorized_position_exit.UltimateExitGatekeeper.can_execute_exit",
        staticmethod(lambda *_args, **_kwargs: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    opened = await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 98.0, 103.0, "test", leverage=5,
    )
    assert opened is True

    original_create_order = exchange.create_order

    async def reject_reduce_order(symbol, order_type, side, qty, price=None, params=None):
        if (params or {}).get("reduceOnly"):
            return {
                "id": "rejected-emergency-close",
                "status": "rejected",
                "amount": qty,
                "filled": 0.0,
            }
        return await original_create_order(symbol, order_type, side, qty, price, params)

    monkeypatch.setattr(exchange, "create_order", reject_reduce_order)
    closed = await account.close_position(
        "DOGE/USDT", 90.0, "EXIT_BY_EXTREME_WATERFALL",
    )

    assert closed is False
    assert "DOGE/USDT" in account.positions
    retry_delay = account._close_retry_after["DOGE/USDT"] - time.time()
    assert 0.0 < retry_delay <= 5.0


@pytest.mark.anyio
async def test_partial_fill_limit_entry_records_actual_margin(tmp_path, monkeypatch):
    """限價單只部分成交時，開倉交易紀錄的「金額」要用實際成交的
    qty×成交價÷槓桿反推，不能直接沿用原本預算的 amount_usdt——否則開倉/
    平倉兩筆紀錄的金額對不上，讓人誤以為部位沒平乾淨（實測 SUI/USDT
    07/29 這筆就是這樣，開倉記成 30U、平倉卻反推出 23.88U）。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )

    class PartialFillExchange(FakeTestnetExchange):
        async def create_order(self, symbol, order_type, side, qty, price=None, params=None):
            if order_type == "limit":
                order = {
                    "id": str(len(self.orders) + 1),
                    "symbol": symbol, "type": order_type, "side": side,
                    "amount": qty, "price": price, "params": params or {},
                }
                self.orders.append(order)
                return order
            return await super().create_order(symbol, order_type, side, qty, price, params)

        async def fetch_order(self, order_id, symbol):
            # 預算算出來的掛單量是 2.5，這裡模擬只成交了 1.5（部分成交）
            return {"status": "closed", "filled": 1.5, "average": 100.0}

    exchange = PartialFillExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    await account.place_limit_entry(
        "DOGE/USDT", "LONG", 100.0, amount_usdt=50.0, sl=98.0, tp=103.0,
        reason="test", atr=1.0, leverage=5, signal_score=100,
        entry_context={
            "btc_regime_at_entry": "CONTRARY",
            "btc_direction_1h_at_entry": -1,
            "btc_score_penalty": 12,
            "btc_allocation_factor": 0.5,
            "btc_pre_penalty_score": 102,
        },
    )
    assert exchange.orders[0]["params"]["timeInForce"] == "GTX"
    await account.check_pending_limit_orders()

    open_trade = account.trades[0]
    assert open_trade["action"] == "OPEN_LONG"
    assert open_trade["qty"] == 1.5
    # 實際金額 = 1.5 * 100 / 5 = 30，不是原本打算的 50
    assert open_trade["amount"] == pytest.approx(30.0)
    assert open_trade["btc_regime_at_entry"] == "CONTRARY"
    assert open_trade["btc_direction_1h_at_entry"] == -1
    assert open_trade["btc_score_penalty"] == 12
    assert open_trade["btc_allocation_factor"] == pytest.approx(0.5)


@pytest.mark.anyio
async def test_repeated_pending_limit_retries_log_only_once(tmp_path, monkeypatch):
    """同一 symbol 連續掛單-撤單（未成交/條件變差）不設冷卻，可以無限次
    重試，但畫面上只印第一次「掛單/撤銷」，之後同樣的循環不再重複印，
    避免同一個 symbol 洗版——底層撤單/重掛的邏輯本身每次都正常執行。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )

    class RetryExchange(FakeTestnetExchange):
        async def create_order(self, symbol, order_type, side, qty, price=None, params=None):
            if order_type == "limit":
                order = {
                    "id": str(len(self.orders) + 1),
                    "symbol": symbol, "type": order_type, "side": side,
                    "amount": qty, "price": price, "params": params or {},
                }
                self.orders.append(order)
                return order
            return await super().create_order(symbol, order_type, side, qty, price, params)

        async def cancel_order(self, order_id, symbol):
            return {}

        async def fetch_order(self, order_id, symbol):
            return {"status": "canceled", "filled": 0.0}

    exchange = RetryExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    for _ in range(5):
        placed = await account.place_limit_entry(
            "DOGE/USDT", "LONG", 100.0, amount_usdt=50.0, sl=98.0, tp=103.0,
            reason="test", atr=1.0, leverage=5, signal_score=100,
        )
        assert placed is True
        await account.cancel_pending_limit("DOGE/USDT", "掛單 30 秒未成交，放棄本次進場")

    assert len(exchange.orders) == 5  # 底層真的掛了 5 次單，不受日誌節流影響
    place_logs = [entry for entry in account.logs if "限價掛單" in entry["text"]]
    cancel_logs = [entry for entry in account.logs if "限價單撤銷" in entry["text"]]
    assert len(place_logs) == 1
    assert len(cancel_logs) == 1


@pytest.mark.anyio
async def test_place_limit_entry_recovers_after_timeout_when_order_actually_placed(tmp_path, monkeypatch):
    """create_order 逾時（執行狀態未知，例如幣安 -1007）時不能直接當失敗
    結束——單子可能其實已經在交易所端掛成功了。查詢 fetch_open_orders()
    如果真的撈到吻合的單，要接手追蹤（回傳True），不能讓主迴圈下一輪
    用同一份訊號重複掛單，在交易所端疊出孤兒限價單。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(testnet_module.asyncio, "sleep", lambda *_a, **_k: asyncio_sleep_stub())

    class TimeoutButActuallyPlacedExchange(FakeTestnetExchange):
        async def create_order(self, symbol, order_type, side, qty, price=None, params=None):
            if order_type == "limit":
                raise ccxt.RequestTimeout("binanceusdm timeout, unknown execution status")
            return await super().create_order(symbol, order_type, side, qty, price, params)

        async def fetch_open_orders(self, symbol):
            return [{"id": "999", "symbol": symbol, "type": "limit", "side": "buy", "price": 100.0}]

    exchange = TimeoutButActuallyPlacedExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    placed = await account.place_limit_entry(
        "DOGE/USDT", "LONG", 100.0, amount_usdt=50.0, sl=98.0, tp=103.0,
        reason="test", atr=1.0, leverage=5, signal_score=100,
    )

    assert placed is True
    assert "DOGE/USDT" in account.pending_limit_orders
    assert account.pending_limit_orders["DOGE/USDT"]["order_id"] == "999"
    assert any("查詢確認已成功掛上" in entry["text"] for entry in account.logs)


@pytest.mark.anyio
async def test_place_limit_entry_fails_after_timeout_when_no_order_found(tmp_path, monkeypatch):
    """逾時後查詢交易所也真的查無此單，才能算失敗結束，安全地讓下一輪
    重新掛單。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(testnet_module.asyncio, "sleep", lambda *_a, **_k: asyncio_sleep_stub())

    class TimeoutAndNeverPlacedExchange(FakeTestnetExchange):
        async def create_order(self, symbol, order_type, side, qty, price=None, params=None):
            if order_type == "limit":
                raise ccxt.RequestTimeout("binanceusdm timeout, unknown execution status")
            return await super().create_order(symbol, order_type, side, qty, price, params)

        async def fetch_open_orders(self, symbol):
            return []

    exchange = TimeoutAndNeverPlacedExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    placed = await account.place_limit_entry(
        "DOGE/USDT", "LONG", 100.0, amount_usdt=50.0, sl=98.0, tp=103.0,
        reason="test", atr=1.0, leverage=5, signal_score=100,
    )

    assert placed is False
    assert "DOGE/USDT" not in account.pending_limit_orders
    assert any("查無成交紀錄" in entry["text"] for entry in account.logs)


@pytest.mark.anyio
async def test_place_limit_entry_timeout_before_price_str_assigned_does_not_crash(tmp_path, monkeypatch):
    """set_leverage（_prepare_leverage 內部）逾時時，price_str 這時還沒
    賦值——實測曾在這裡觸發 UnboundLocalError（'cannot access local
    variable price_str where it is not associated with a value'），把
    整個主迴圈拖垮。price_str 現在移到 try 區塊外先算好，這裡確保逾時
    發生在 create_order 之前也不會炸掉。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(testnet_module.asyncio, "sleep", lambda *_a, **_k: asyncio_sleep_stub())

    class LeverageTimeoutExchange(FakeTestnetExchange):
        async def set_leverage(self, leverage, symbol):
            raise ccxt.RequestTimeout("binanceusdm timeout, unknown execution status")

        async def fetch_open_orders(self, symbol):
            return []

    exchange = LeverageTimeoutExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    placed = await account.place_limit_entry(
        "DOGE/USDT", "LONG", 100.0, amount_usdt=50.0, sl=98.0, tp=103.0,
        reason="test", atr=1.0, leverage=5, signal_score=100,
    )

    assert placed is False
    assert any("查無成交紀錄" in entry["text"] for entry in account.logs)


@pytest.mark.anyio
async def test_place_limit_entry_rejects_zero_amount(tmp_path, monkeypatch):
    """amount_usdt<=0 時要提早拒絕、印出警告，不能讓 qty=0 一路送進
    exchange.amount_to_precision() 炸出未捕捉的交易所例外——實測
    DOGE/USDT 07/29 這筆就是 MIN_SCORE_THRESHOLD 跟 POSITION_SIZE_TIERS
    最低檔沒對齊，算出 amount_usdt=0，把整個主迴圈拖垮反覆重炸。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    placed = await account.place_limit_entry(
        "DOGE/USDT", "LONG", 100.0, amount_usdt=0.0, sl=98.0, tp=103.0,
        reason="test", atr=1.0, leverage=5, signal_score=100,
    )

    assert placed is False
    assert len(exchange.orders) == 0
    assert any("金額為 0" in entry["text"] for entry in account.logs)


@pytest.mark.anyio
async def test_open_position_rejects_zero_amount(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    success = await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 0.0, 98.0, 103.0, "test",
        atr=1.0, leverage=5, signal_score=100,
    )

    assert success is False
    assert len(exchange.orders) == 0
    assert any("金額為 0" in entry["text"] for entry in account.logs)


@pytest.mark.anyio
async def test_refresh_flags_profit_alert_when_giveback_from_peak(tmp_path, monkeypatch):
    """獲利了結參考提醒：目前還有獲利，但從至今最高浮盈回吐超過
    PROFIT_ALERT_GIVEBACK_RATIO，就標記 profit_alert=True。純顯示用，
    不影響三階段自動移動停利（那套維持原樣，這裡另外疊加一個提醒）。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    # 進場 100，目前標記價 105（浮盈 5%），但歷史最高浮盈曾到 10%，
    # 回吐 = (10%-5%)/10% = 50% >= 20% 門檻，應該觸發提醒。
    account.positions["DOGE/USDT"] = {
        "side": "LONG", "entry_price": 100.0, "qty": 100.0,
    }
    account.position_meta["DOGE/USDT"] = {"highest_pnl_pct": 0.10}
    exchange.positions = [{
        "symbol": "DOGEUSDT", "positionAmt": "100", "entryPrice": "100",
        "markPrice": "105", "leverage": "5", "unRealizedProfit": "50",
    }]

    await account.refresh(force=True)

    pos = account.positions["DOGE/USDT"]
    assert pos["profit_alert"] is True
    assert pos["peak_pnl_pct"] == pytest.approx(0.10)


@pytest.mark.anyio
async def test_refresh_uses_lobster_quote_when_exchange_mark_is_entry_fallback(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    account.tickers = {"龙虾/USDT": 0.0276}
    account.positions["LOBSTER/USDT"] = {
        "side": "SHORT", "entry_price": 0.028, "qty": 1000.0,
    }
    account.position_meta["LOBSTER/USDT"] = {
        "entry_mode": "WILD_SWING",
        "highest_price": 0.0284,
        "lowest_price": 0.0275,
        "profit_floor_armed": True,
    }
    exchange.positions = [{
        "symbol": "LOBSTERUSDT",
        "positionAmt": "-1000",
        "entryPrice": "0.028",
        "markPrice": "0.028",
        "leverage": "5",
        "unRealizedProfit": "0",
    }]

    await account.refresh(force=True)

    position = account.positions["LOBSTER/USDT"]
    assert position["mark_price"] == pytest.approx(0.0276)
    assert position["unrealized_pnl"] == pytest.approx(0.4)
    assert position["highest_price"] == pytest.approx(0.0284)
    assert position["lowest_price"] == pytest.approx(0.0275)
    assert position["profit_floor_armed"] is True
    assert position["peak_pnl_pct"] == pytest.approx(
        (0.028 - 0.0276) / 0.028,
    )


@pytest.mark.anyio
async def test_testnet_legacy_peak_drawdown_does_not_authorize_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_PROFIT_GIVEBACK_EXIT", True)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", False)
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    account.position_meta["BTC/USDT"] = {
        "sl": 102.0,
        "tp": 500.0,
        "atr": 1.0,
        "highest_pnl_pct": 0.10,
    }
    exchange.positions = [{
        "symbol": "BTCUSDT",
        "positionAmt": "1",
        "entryPrice": "100",
        "markPrice": "102",
        "leverage": "1",
        "unRealizedProfit": "2",
    }]
    account.last_sync_at = 0

    await account.update_positions({"BTC/USDT": 102.0})

    assert "BTC/USDT" in account.positions
    assert account.trades == []
    assert exchange.orders == []


@pytest.mark.anyio
async def test_refresh_no_profit_alert_when_still_near_peak(tmp_path, monkeypatch):
    """浮盈還貼在高點附近（回吐幅度小於門檻），不誤報。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    # 浮盈 4.5%，歷史最高 5%，回吐僅 10% < 20% 門檻。
    account.position_meta["DOGE/USDT"] = {"highest_pnl_pct": 0.05}
    exchange.positions = [{
        "symbol": "DOGEUSDT", "positionAmt": "100", "entryPrice": "100",
        "markPrice": "104.5", "leverage": "5", "unRealizedProfit": "45",
    }]

    await account.refresh(force=True)

    pos = account.positions["DOGE/USDT"]
    assert pos["profit_alert"] is False



@pytest.mark.skip(reason="early profit guard removed")
@pytest.mark.anyio
async def test_testnet_early_profit_guard_closes_on_giveback(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_TRAILING_STOP", True)
    monkeypatch.setattr(testnet_module, "USE_NATIVE_TRAILING_STOP", False)
    monkeypatch.setattr(testnet_module, "TRAILING_TRIGGER_PCT", 1.0)
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    account.position_meta["DOGE/USDT"] = {
        "sl": 98.0, "tp": 105.0, "atr": 1.0, "highest_pnl_pct": 0.0,
    }
    exchange.positions = [{
        "symbol": "DOGEUSDT", "positionAmt": "10", "entryPrice": "100.0",
        "markPrice": "100.31", "leverage": "5", "unRealizedProfit": "3.1",
    }]
    account.last_sync_at = 0
    await account.update_positions({"DOGE/USDT": 100.31})
    assert account.position_meta["DOGE/USDT"]["early_profit_guard_armed"] is True
    assert account.position_meta["DOGE/USDT"].get("is_breakeven_moved") is not True

    exchange.positions[0]["markPrice"] = "100.20"
    exchange.positions[0]["unRealizedProfit"] = "2.0"
    account.last_sync_at = 0
    await account.update_positions({"DOGE/USDT": 100.20})

    assert "DOGE/USDT" not in account.positions
    assert account.trades[0]["reason"] == "早期獲利保護回吐平倉"


@pytest.mark.anyio
async def test_testnet_legacy_bounce_guard_does_not_place_stop_market(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_EARLY_PROFIT_GUARD", True)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", True)
    monkeypatch.setattr(testnet_module, "BOUNCE_EARLY_PROFIT_GUARD_TRIGGER_PCT", 0.0023)
    monkeypatch.setattr(testnet_module, "BOUNCE_EARLY_PROFIT_GUARD_EXIT_PCT", 0.0020)
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    account.position_meta["HEI/USDT"] = {
        "sl": 101.0, "tp": 0.0, "atr": 1.0, "highest_pnl_pct": 0.0,
        "profit_profile": "BOUNCE",
    }
    exchange.positions = [{
        "symbol": "HEIUSDT", "positionAmt": "-10", "entryPrice": "100.0",
        "markPrice": "99.66", "leverage": "5", "unRealizedProfit": "3.4",
    }]
    account.last_sync_at = 0

    await account.update_positions({"HEI/USDT": 99.66})

    meta = account.position_meta["HEI/USDT"]
    assert meta.get("early_profit_guard_armed") is not True
    assert meta["sl"] == pytest.approx(101.0)
    assert meta.get("is_breakeven_moved") is not True
    assert exchange.orders == []


@pytest.mark.skip(reason="early profit guard removed")
@pytest.mark.anyio
async def test_small_atr_profit_waits_instead_of_arming_loss_making_breakeven(
    tmp_path, monkeypatch
):
    """US/USDT型案例：0.28%毛利雖已超過1.2 ATR，仍不足以覆蓋
    雙邊費用與市價滑點安全帶，不得啟動早期保護或把SL推進淨虧區。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_TRAILING_STOP", True)
    monkeypatch.setattr(testnet_module, "USE_NATIVE_TRAILING_STOP", True)
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    account.position_meta["US/USDT"] = {
        "sl": 101.0, "tp": 95.0, "atr": 0.10, "highest_pnl_pct": 0.0,
    }
    exchange.positions = [{
        "symbol": "USUSDT", "positionAmt": "-10", "entryPrice": "100.0",
        "markPrice": "99.72", "leverage": "2", "unRealizedProfit": "2.8",
    }]
    account.last_sync_at = 0
    previous_order_count = len(exchange.orders)

    await account.update_positions({"US/USDT": 99.72})

    meta = account.position_meta["US/USDT"]
    assert meta.get("early_profit_guard_armed") is not True
    assert meta.get("is_breakeven_moved") is not True
    assert meta["sl"] == pytest.approx(101.0)
    assert not any(order["type"] == "STOP_MARKET" for order in exchange.orders[previous_order_count:])


@pytest.mark.anyio
async def test_testnet_legacy_profit_bank_does_not_install_stop(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "profit_bank.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_PROFIT_BANK", True)
    monkeypatch.setattr(testnet_module, "PROFIT_BANK_TRIGGER_PCT", 0.0035)
    monkeypatch.setattr(testnet_module, "PROFIT_BANK_LOCK_PCT", 0.0025)
    monkeypatch.setattr(testnet_module, "PROFIT_BANK_CAPTURE_RATIO", 0.70)
    monkeypatch.setattr(testnet_module, "PROFIT_BANK_MIN_STEP_PCT", 0.0002)
    monkeypatch.setattr(testnet_module, "ENABLE_TRAILING_STOP", False)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", True)
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    account.position_meta["DOGE/USDT"] = {
        "sl": 99.0, "tp": 105.0, "atr": 1.0,
        "initial_risk": 1.0, "highest_pnl_pct": 0.0,
    }
    exchange.positions = [{
        "symbol": "DOGEUSDT", "positionAmt": "10", "entryPrice": "100.0",
        "markPrice": "100.35", "leverage": "5", "unRealizedProfit": "3.5",
    }]
    account.last_sync_at = 0

    await account.update_positions({"DOGE/USDT": 100.35})

    meta = account.position_meta["DOGE/USDT"]
    assert meta["sl"] == pytest.approx(99.0)
    assert meta.get("profit_bank_armed") is not True
    assert meta.get("is_breakeven_moved") is not True
    assert exchange.orders == []


@pytest.mark.anyio
async def test_legacy_percentage_trailing_does_not_replace_protection(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", False)
    monkeypatch.setattr(testnet_module, "ENABLE_TRAILING_STOP", True)
    monkeypatch.setattr(testnet_module, "TRAILING_TRIGGER_PCT", 0.008)
    monkeypatch.setattr(testnet_module, "TRAILING_TRIGGER_R_MULT", 1.5)
    monkeypatch.setattr(testnet_module, "TRAILING_CALLBACK_R_MULT", 0.5)
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "USE_NATIVE_TRAILING_STOP", False)
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    account.position_meta["DOGE/USDT"] = {
        "sl": 99.8,
        "tp": 105.0,
        "atr": 1.0,
        "initial_risk": 0.2,
        "highest_pnl_pct": 0.0,
        "outer_run_active": True,
    }
    account.positions["DOGE/USDT"] = {
        "side": "LONG", "entry_price": 100.0, "qty": 10.0,
    }
    exchange.positions = [{
        "symbol": "DOGEUSDT",
        "positionAmt": "10",
        "entryPrice": "100.0",
        "markPrice": "100.32",
        "leverage": "5",
        "unRealizedProfit": "3.2",
    }]
    account.last_sync_at = 0
    previous_order_count = len(exchange.orders)

    await account.update_positions({"DOGE/USDT": 100.32})

    meta = account.position_meta["DOGE/USDT"]
    # 0.32% 尚未達固定 0.8%，但已超過窄止損單的 1.5R（0.30%）。
    assert meta["highest_pnl_pct"] == pytest.approx(0.0032)
    assert meta.get("is_breakeven_moved") is not True
    assert meta["sl"] == pytest.approx(99.8)
    assert meta["tp"] == 105.0
    assert account.positions["DOGE/USDT"]["tp"] == 105.0
    assert exchange.orders[previous_order_count:] == []


@pytest.mark.anyio
async def test_external_close_classifies_exchange_tp_and_price_fallback_sl(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    account = BinanceTestnetAccount(FakeTestnetExchange())
    position = {
        "side": "LONG", "entry_price": 100.0, "sl": 98.0, "tp": 104.0,
    }

    exit_type, reason = await account._classify_external_close(
        "DOGE/USDT", position,
        [{"type": "TAKE_PROFIT_MARKET", "price": 104.0, "amount": 1.0}],
        104.0,
    )
    assert exit_type == "TP"
    assert "Take-Profit" in reason

    exit_type, reason = await account._classify_external_close(
        "DOGE/USDT", position, [], 97.9,
    )
    assert exit_type == "SL"
    assert "Stop-Loss" in reason


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("position", "close_price"),
    [
        ({"side": "LONG", "entry_price": 100.0, "sl": 100.5, "tp": 104.0}, 100.4),
        ({"side": "SHORT", "entry_price": 100.0, "sl": 99.5, "tp": 96.0}, 99.6),
    ],
)
async def test_external_stop_on_favorable_side_is_profit_protection(
    tmp_path, monkeypatch, position, close_price
):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    account = BinanceTestnetAccount(FakeTestnetExchange())

    exit_type, reason = await account._classify_external_close(
        "DOGE/USDT", position,
        [{"type": "STOP", "price": close_price, "amount": 1.0}],
        close_price,
    )

    assert exit_type == "PROFIT_PROTECT"
    assert "Profit-Protect" in reason


@pytest.mark.anyio
async def test_disable_take_profit_prevents_tp_order(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "DISABLE_TAKE_PROFIT", True)
    monkeypatch.setattr(testnet_module, "ENABLE_EXCHANGE_INITIAL_STOP_LOSS", True)
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)

    await account.initialize()
    success = await _open_account_transport(
        account,
        "DOGE/USDT",
        "LONG",
        100.0,
        50.0,
        98.0,
        103.0,
        "Fast_Keltner_SuperTrend",
        atr=1.0,
        leverage=5,
        signal_score=100,
    )

    assert success is True
    assert [order["type"] for order in exchange.orders] == ["market"]
    assert "DOGE/USDT" in account.positions
    assert account.positions["DOGE/USDT"]["tp"] == 0.0


@pytest.mark.anyio
async def test_partial_close_position(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    # Open LONG position
    await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, amount_usdt=50.0, sl=95.0, tp=110.0, reason="test", leverage=5
    )

    pos = account.positions["DOGE/USDT"]
    qty_before = pos["qty"]

    # Partial close 50%
    success = await account.partial_close_position(
        "DOGE/USDT", current_price=101.0, close_reason="手動平倉",
        fraction=0.5, is_manual=True,
    )
    assert success is True
    assert "DOGE/USDT" not in account.pending_limit_orders

    # Check that position still exists but qty is halved
    assert "DOGE/USDT" in account.positions
    pos_after = account.positions["DOGE/USDT"]
    assert pos_after["qty"] == qty_before * 0.5
    assert account.position_meta["DOGE/USDT"]["is_half_closed"] is True

    # Check that last trade is PARTIAL_CLOSE_LONG
    assert account.trades[0]["action"] == "PARTIAL_CLOSE_LONG"
    assert account.trades[0]["status"] == "PARTIAL_CLOSED"


@pytest.mark.anyio
async def test_account_open_without_market_data_is_blocked_by_real_entry_gates(
    tmp_path, monkeypatch, _account_transport_policy,
):
    for module, name, original in _account_transport_policy:
        monkeypatch.setattr(module, name, original)
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "entry-blocked.json"))
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()

    assert not await account.open_position(
        "DOGE/USDT", "LONG", 100.0, 50.0, 95.0, 110.0, "test",
        atr=1.0, leverage=5,
    )
    assert exchange.orders == []
    assert account.positions == {}
    assert account.trades == []
    assert any(
        "BLOCKED_ENTRY_MATH_SNAPSHOT_UNAVAILABLE" in item["text"]
        or "BLOCKED_KC_OVERALL_STRUCTURE:CHOP_BOX" in item["text"]
        or "[攔截開單] KC 整體處於水平箱體或三軌未同步，放棄進場" in item["text"]
        for item in account.logs
    )


@pytest.mark.anyio
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
async def test_partial_close_preserves_pending_entry_until_reconciliation(
    tmp_path, monkeypatch, side,
):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "partial-pending.json"))
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    assert await _open_account_transport(
        account,
        "DOGE/USDT", side, 100.0, 50.0,
        95.0 if side == "LONG" else 105.0,
        110.0 if side == "LONG" else 90.0, "test",
        atr=1.0, leverage=5,
    )
    pending = {"order_id": "pending-entry", "side": side}
    account.pending_limit_orders["DOGE/USDT"] = pending
    quantity = account.positions["DOGE/USDT"]["qty"]
    orders = list(exchange.orders)
    trades = list(account.trades)
    cancelled = list(exchange.cancelled)

    assert not await account.partial_close_position(
        "DOGE/USDT", 101.0, "手動平倉", fraction=0.5, is_manual=True,
    )
    assert account.pending_limit_orders["DOGE/USDT"] == pending
    assert account.positions["DOGE/USDT"]["qty"] == quantity
    assert exchange.orders == orders
    assert exchange.cancelled == cancelled
    assert account.trades == trades
    assert "DOGE/USDT" not in account.closing_lock
    assert any(
        "PARTIAL_EXIT_BLOCKED_PENDING_ENTRY" in item["text"]
        for item in account.logs
    )


@pytest.mark.anyio
async def test_native_trailing_stop_uses_algo_order_endpoint(tmp_path, monkeypatch):
    """Binance 已把 TRAILING_STOP_MARKET 遷移到 Algo Order API。"""
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))

    class RecordingExchange(FakeTestnetExchange):
        def __init__(self):
            super().__init__()
            self.request_calls = []

        async def request(self, path, api, method, params):
            self.request_calls.append((path, api, method, dict(params)))
            return await super().request(path, api, method, params)

    exchange = RecordingExchange()
    account = BinanceTestnetAccount(exchange)

    result = await account._place_native_trailing_stop(
        "DOGE/USDT",
        "sell",
        10.0,
        atr_pct=0.01,
        tier=3,
        highest_pnl=0.06,
        activation_price=106.0,
    )

    path, api, method, params = exchange.request_calls[-1]
    assert (path, api, method) == ("algoOrder", "fapiPrivate", "POST")
    assert params["algoType"] == "CONDITIONAL"
    assert params["type"] == "TRAILING_STOP_MARKET"
    assert params["activationPrice"] == "106.0"
    assert result["callbackRate"] == params["callbackRate"]


@pytest.mark.anyio
async def test_legacy_native_trailing_is_not_attempted_without_exit_authority(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "testnet.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_TRAILING_STOP", True)
    monkeypatch.setattr(testnet_module, "USE_NATIVE_TRAILING_STOP", True)
    monkeypatch.setattr(
        BinanceTestnetAccount,
        "credentials_configured",
        staticmethod(lambda: True),
    )

    class TrailingRejectedExchange(FakeTestnetExchange):
        def __init__(self):
            super().__init__()
            self.request_calls = []
            self.trailing_attempts = 0

        async def request(self, path, api, method, params):
            self.request_calls.append((path, api, method, dict(params)))
            if method == "POST" and params.get("type") == "TRAILING_STOP_MARKET":
                self.trailing_attempts += 1
                raise ccxt.ExchangeError("binanceusdm error -4120")
            return await super().request(path, api, method, params)

    exchange = TrailingRejectedExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    account.position_meta["DOGE/USDT"] = {
        "sl": 98.0,
        "outer_run_active": True,
        "tp": 0.0,
        "atr": 1.0,
        "highest_pnl_pct": 0.0,
    }
    exchange.positions = [{
        "symbol": "DOGEUSDT",
        "positionAmt": "10",
        "entryPrice": "100.0",
        "markPrice": "106.0",
        "leverage": "5",
        "unRealizedProfit": "60",
    }]
    account.last_sync_at = 0

    await account.update_positions({"DOGE/USDT": 106.0})

    meta = account.position_meta["DOGE/USDT"]
    restored_stops = [
        params for path, _api, method, params in exchange.request_calls
        if path == "algoOrder" and method == "POST" and params.get("type") == "STOP_MARKET"
    ]
    assert exchange.trailing_attempts == 0
    assert restored_stops == []
    assert meta["sl"] == 98.0
    assert not meta.get("native_trailing_retry_after")

    await account.update_positions({"DOGE/USDT": 106.0})
    assert exchange.trailing_attempts == 0


@pytest.mark.anyio
async def test_testnet_market_entry_rejects_existing_pending_order(tmp_path, monkeypatch):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "pending-conflict.json"))
    monkeypatch.setattr(
        BinanceTestnetAccount, "credentials_configured", staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    account.pending_limit_orders["DOGE/USDT"] = {"side": "LONG"}

    opened = await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 95.0, 105.0, "conflict",
        leverage=5, signal_score=80,
    )

    assert opened is False
    assert account.positions == {}
    assert exchange.orders == []


@pytest.mark.anyio
@pytest.mark.parametrize("fraction", [0.0, 1.0, 1.2])
async def test_testnet_partial_close_rejects_non_partial_fraction(
    tmp_path, monkeypatch, fraction,
):
    monkeypatch.setattr(
        testnet_module, "STATE_FILE", str(tmp_path / f"invalid-partial-{fraction}.json"),
    )
    monkeypatch.setattr(
        BinanceTestnetAccount, "credentials_configured", staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    assert await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 95.0, 110.0, "open", atr=1.0, leverage=5,
    ), account.logs
    qty_before = account.positions["DOGE/USDT"]["qty"]
    orders_before = len(exchange.orders)

    closed = await account.partial_close_position(
        "DOGE/USDT", 101.0, "手動平倉", fraction=fraction, is_manual=True,
    )

    assert closed is False
    assert account.positions["DOGE/USDT"]["qty"] == qty_before
    assert len(exchange.orders) == orders_before


@pytest.mark.anyio
async def test_testnet_dca_pending_top_up_requires_stage_two_and_same_side(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(testnet_module, "STATE_FILE", str(tmp_path / "dca-pending.json"))
    monkeypatch.setattr(testnet_module, "ENABLE_DCA_LIMIT", True)
    monkeypatch.setattr(
        BinanceTestnetAccount, "credentials_configured", staticmethod(lambda: True),
    )
    exchange = FakeTestnetExchange()
    account = BinanceTestnetAccount(exchange)
    await account.initialize()
    assert await _open_account_transport(
        account,
        "DOGE/USDT", "LONG", 100.0, 50.0, 95.0, 110.0, "open", atr=1.0, leverage=5,
    ), account.logs

    stage_one = await account.place_limit_entry(
        "DOGE/USDT", "LONG", 99.0, 10.0, 94.0, 109.0, "bad stage",
        atr=1.0, leverage=5, signal_score=80,
        entry_context={"entry_mode": "BREAKOUT", "dca_stage": 1},
    )
    opposite = await account.place_limit_entry(
        "DOGE/USDT", "SHORT", 101.0, 10.0, 106.0, 91.0, "bad side",
        atr=1.0, leverage=5, signal_score=80,
        entry_context={"entry_mode": "BREAKOUT", "dca_stage": 2},
    )
    valid = await account.place_limit_entry(
        "DOGE/USDT", "LONG", 99.0, 10.0, 94.0, 109.0, "valid DCA",
        atr=1.0, leverage=5, signal_score=80,
        entry_context={"entry_mode": "BREAKOUT", "dca_stage": 2},
    )

    assert stage_one is False
    assert opposite is False
    assert valid is True, account.logs
    assert account.pending_limit_orders["DOGE/USDT"]["side"] == "LONG"
