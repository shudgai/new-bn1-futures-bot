import asyncio
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.services.entry_firewall import validate_account_entry
from core.services.wait_entry_authority import WaitEntryAuthority


@pytest.fixture(autouse=True)
def forbid_local_vision_in_entry_path(monkeypatch):
    from core.services import ai_chart_advisor

    def forbidden(*_args, **_kwargs):
        raise AssertionError("entry firewall must not invoke chart vision")

    monkeypatch.setattr(
        ai_chart_advisor.ai_chart_advisor,
        "inspect_state",
        forbidden,
    )
    monkeypatch.setattr(ai_chart_advisor.ai_chart_advisor, "schedule_update", forbidden)


def _candle(timestamp, opening, closing, *, atr=2.0, span=1.0, is_closed=True):
    wick = (span - abs(closing - opening)) / 2
    return {
        "timestamp": timestamp,
        "open": opening,
        "high": max(opening, closing) + wick,
        "low": min(opening, closing) - wick,
        "close": closing,
        "atr": atr,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "kc_middle": 100.0,
        "ma15": 100.0,
        "is_closed": is_closed,
    }


def _htf_frame(timeframe_ms, side):
    direction = 1.0 if side == "LONG" else -1.0
    current_middle = 100.0
    previous_middle = current_middle - direction * 0.2
    close = current_middle + direction * 0.4
    end = int(time.time() * 1000 // timeframe_ms) * timeframe_ms
    frame = pd.DataFrame([
        {
            "timestamp": end - 2 * timeframe_ms,
            "open": close - direction * 0.1,
            "high": close + 1.0, "low": close - 1.0,
            "close": close - direction * 0.2,
            "kc_middle": previous_middle,
            "kc_upper": 120.0, "kc_lower": 80.0,
            "ema20": previous_middle, "atr": 2.0, "is_closed": True,
        },
        {
            "timestamp": end - timeframe_ms,
            "open": close - direction * 0.1,
            "high": close + 1.0, "low": close - 1.0,
            "close": close,
            "kc_middle": current_middle,
            "kc_upper": 120.0, "kc_lower": 80.0,
            "ema20": current_middle, "atr": 2.0, "is_closed": True,
        },
    ])
    frame.attrs["timeframe_ms"] = timeframe_ms
    return frame


def _wait_account(tmp_path, symbol="CAP/USDT", side="LONG"):
    authority = WaitEntryAuthority(tmp_path / "wait.json")
    live_time = int(time.time() * 1000 // 60_000) * 60_000
    first_time, setup_time = live_time - 120_000, live_time - 60_000
    first = _candle(first_time, 100, 100)
    setup = _candle(setup_time, 100, 99.6 if side == "LONG" else 100.4)
    live = _candle(live_time, 100, 100.2, span=2.4, is_closed=False)
    if side == "LONG":
        first.update(ma5=99.0, ma15=100.0, kc_middle=100.0)
        setup.update(ma5=100.5, ma15=100.0, kc_middle=100.1)
        kc_lower, kc_upper = 90.1, 110.1
        history_middle = lambda index: 98.0 + 0.15 * index
    else:
        first.update(ma5=101.0, ma15=100.2, kc_middle=100.1)
        setup.update(ma5=99.5, ma15=100.0, kc_middle=99.9)
        kc_lower, kc_upper = 89.9, 109.9
        history_middle = lambda index: 101.4 - 0.1 * index
    live.update(kc_lower=kc_lower, kc_upper=kc_upper)
    live["kc_middle"] = setup["kc_middle"]
    quote = 101.0 if side == "LONG" else 99.0
    history = []
    for index in range(13):
        timestamp = first_time - (13 - index) * 60_000
        middle = history_middle(index)
        candle = _candle(timestamp, 100, 100)
        candle.update(
            ma5=86.0 + index if side == "LONG" else 114.0 - index,
            ma15=87.0 + index if side == "LONG" else 113.0 - index,
            kc_middle=middle,
            kc_lower=middle - 10.0,
            kc_upper=middle + 10.0,
        )
        history.append(candle)
    first.update(kc_lower=kc_lower, kc_upper=kc_upper)
    setup.update(kc_lower=kc_lower, kc_upper=kc_upper)
    authority.observe(
        symbol, [first], _candle(setup_time, 100, 100, is_closed=False), 100,
        quote_fresh=True, position_open=False,
        authoritative_position_state=True,
    )
    candidate = authority.observe(
        symbol, [first, setup], live, quote,
        quote_fresh=True, position_open=False,
        authoritative_position_state=True,
    )
    assert candidate["status"] == "TRIGGER_AVAILABLE"
    assert authority.claim(candidate["trigger_id"])
    client_order_id = "WAIT" + candidate["trigger_id"][:32]
    assert authority.bind_order_identity(candidate["trigger_id"], client_order_id)

    frame = pd.DataFrame([
        *history,
        {**first, "is_closed": True},
        {**setup, "is_closed": True},
        live,
    ])
    frame.attrs["entry_finality_verified"] = True
    frame.attrs["timeframe_ms"] = 60_000
    frame.attrs["snapshot_ms"] = time.time() * 1000
    htf_up = {"prev_mid": 100.0, "mid": 100.1}
    htf_down = {"prev_mid": 100.1, "mid": 100.0}
    aligned_htf = htf_up if side == "LONG" else htf_down
    frame.attrs["htf_trend_summary"] = {
        "5m": dict(aligned_htf),
        "15m": dict(aligned_htf),
    }
    frame.attrs["df_5m"] = _htf_frame(300_000, side)
    frame.attrs["df_15m"] = _htf_frame(900_000, side)
    account = SimpleNamespace(
        positions={},
        closing_lock=set(),
        pending_limit_orders={},
        wait_entry_authority=authority,
        entry_frame_provider=lambda _symbol: _async_frame(frame),
        wait_quote_provider=lambda _symbol: {
            "price": quote,
            "observed_at": time.monotonic(),
        },
    )
    return account, candidate, frame


def _validate_wait_candidate(account, candidate, side):
    trigger_id = candidate["trigger_id"]
    return asyncio.run(validate_account_entry(
        account,
        "CAP/USDT",
        side,
        {
            "entry_mode": "CHANNEL_SWING",
            "entry_authority": "WAIT",
            "source": "WAIT_1M",
            "wait_trigger": candidate,
            "wait_trigger_id": trigger_id,
            "wait_client_order_id": "WAIT" + trigger_id[:32],
            "entry_authority_claim_id": trigger_id,
            "entry_client_order_id": "WAIT" + trigger_id[:32],
            "position_uuid": account.wait_entry_authority.position_uuid_for_trigger(
                trigger_id,
            ),
        },
    ))


async def _async_frame(frame):
    return frame


@pytest.mark.parametrize("symbol", ["龙虾/USDT", "CAP/USDT"])
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_unverified_wait_frame_releases_paper_entry_reservation(tmp_path, monkeypatch, symbol, side):
    from core import config
    from core.paper_account import PaperAccount

    monkeypatch.setattr("core.paper_account.STATE_FILE", str(tmp_path / "account.json"))
    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "ENTRY_SUBMISSION_ENABLED", True)
    monkeypatch.setattr(config, "CLOSE_ONLY_MODE", False)
    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    prepared, trigger, frame = _wait_account(tmp_path, symbol, side)
    invalid_frame = frame.copy()
    invalid_frame.attrs["entry_finality_verified"] = False
    account = PaperAccount()
    account.wait_entry_authority = prepared.wait_entry_authority
    account.wait_quote_provider = prepared.wait_quote_provider
    account.entry_frame_provider = lambda _symbol: _async_frame(invalid_frame)

    async def allow_math(*args, **kwargs):
        return True, "TEST_AUTHORIZED"

    monkeypatch.setattr("core.services.math_execution_gate.validate_entry_at_execution", allow_math)
    trigger_id = trigger["trigger_id"]
    client_id = "WAIT" + trigger_id[:32]
    context = {
        "entry_mode": "CHANNEL_SWING",
        "entry_authority": "WAIT",
        "source": "WAIT_1M",
        "entry_gate_frame": frame,
        "frame": frame,
        "wait_trigger": trigger,
        "wait_trigger_id": trigger_id,
        "wait_client_order_id": client_id,
        "entry_authority_claim_id": trigger_id,
        "entry_client_order_id": client_id,
        "position_uuid": account.wait_entry_authority.position_uuid_for_trigger(trigger_id),
    }

    opened = asyncio.run(account.open_position(
        symbol, side, 101 if side == "LONG" else 99, 10, 0, 0,
        "WAIT_LIVE_BIG_TRIGGER", atr=2, leverage=5, entry_context=context,
    ))
    assert opened is False
    assert account.open_reject_reasons[symbol] == "[FORBIDDEN_ENTRY] WAIT_UNVERIFIED_MARKET_DATA"
    assert symbol not in account._paper_entry_in_progress
    assert not account.positions
    from core.services.paper_entry_guard import paper_cross_ledger_entry_problem
    assert paper_cross_ledger_entry_problem(account, symbol) is None


@pytest.mark.parametrize("failure", ["error", "cancel"])
def test_unknown_paper_entry_keeps_reservation(tmp_path, monkeypatch, failure):
    from core.paper_account import PaperAccount
    from core.services.paper_entry_guard import paper_cross_ledger_entry_problem

    monkeypatch.setattr("core.paper_account.STATE_FILE", str(tmp_path / "account.json"))
    account = PaperAccount()
    symbol = "龙虾/USDT"

    async def unknown(*args, **kwargs):
        if failure == "cancel":
            raise asyncio.CancelledError()
        raise RuntimeError("outcome unknown")

    monkeypatch.setattr(account, "_open_position_unlocked", unknown)
    with pytest.raises(RuntimeError if failure == "error" else asyncio.CancelledError):
        asyncio.run(account.open_position(symbol, "SHORT", 99, 10, 0, 0, "test"))
    assert paper_cross_ledger_entry_problem(account, symbol) == "BLOCKED_PAPER_ENTRY_IN_PROGRESS"


@pytest.mark.parametrize(
    ("symbol", "side"),
    [
        ("LOBSTER/USDT", "LONG"),
        ("LOBSTER/USDT", "SHORT"),
        ("CAP/USDT", "LONG"),
        ("CAP/USDT", "SHORT"),
    ],
)
def test_final_wait_firewall_revalidates_claimed_live_trigger(
    tmp_path, monkeypatch, symbol, side,
):
    from core import config

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, _ = _wait_account(tmp_path, symbol=symbol, side=side)
    result = asyncio.run(validate_account_entry(
        account,
        symbol,
        side,
        {
            "entry_mode": "CHANNEL_SWING",
            "entry_authority": "WAIT",
            "source": "WAIT_1M",
            "wait_trigger": candidate,
            "wait_trigger_id": candidate["trigger_id"],
            "wait_client_order_id": "WAIT" + candidate["trigger_id"][:32],
            "entry_authority_claim_id": candidate["trigger_id"],
            "entry_client_order_id": "WAIT" + candidate["trigger_id"][:32],
            "position_uuid": account.wait_entry_authority.position_uuid_for_trigger(
                candidate["trigger_id"],
            ),
        },
    ))

    assert result["type"] == "WAIT_LIVE_BIG_TRIGGER"
    assert result["side"] == side
    assert result["confirmation_bar_id"] == candidate["live_bar_id"]


@pytest.mark.parametrize(
    "mutation", ["down_slope", "below_middle", "kc_down"],
)
def test_wait_firewall_does_not_add_redundant_1m_kc_and_slope_vetoes(
    tmp_path, monkeypatch, mutation,
):
    from core import config

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, frame = _wait_account(tmp_path)
    if mutation == "down_slope":
        frame.loc[frame.index[-3], "ma5"] = 101.0
        frame.loc[frame.index[-3], "ma15"] = 102.0
        frame.loc[frame.index[-2], "ma5"] = 100.5
    elif mutation == "below_middle":
        frame.loc[frame.index[-2], "kc_middle"] = 102.0
    else:
        closed_kc_index = frame.index[-2]
        previous_closed_kc_index = frame.index[-3]
        frame.loc[closed_kc_index, "kc_middle"] = (
            frame.loc[previous_closed_kc_index, "kc_middle"] - 0.1
        )
        frame.loc[closed_kc_index, "channel_state"] = "KC向下"

    result = _validate_wait_candidate(account, candidate, "LONG")
    assert result["type"] == "WAIT_LIVE_BIG_TRIGGER"


def test_final_wait_continuation_does_not_require_a_fresh_ma_cross(
    tmp_path, monkeypatch,
):
    from core import config

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, frame = _wait_account(tmp_path)
    frame.loc[frame.index[-3], "ma5"] = 99.5
    frame.loc[frame.index[-3], "ma15"] = 99.0

    result = asyncio.run(validate_account_entry(
        account,
        "CAP/USDT",
        "LONG",
        {
            "entry_mode": "CHANNEL_SWING",
            "entry_authority": "WAIT",
            "source": "WAIT_1M",
            "wait_trigger": candidate,
            "wait_trigger_id": candidate["trigger_id"],
            "wait_client_order_id": "WAIT" + candidate["trigger_id"][:32],
            "entry_authority_claim_id": candidate["trigger_id"],
            "entry_client_order_id": "WAIT" + candidate["trigger_id"][:32],
            "position_uuid": account.wait_entry_authority.position_uuid_for_trigger(
                candidate["trigger_id"],
            ),
        },
    ))

    assert result["type"] == "WAIT_LIVE_BIG_TRIGGER"
    assert result["side"] == "LONG"


def test_wait_firewall_ignores_ma_mutations_for_wait_authority(
    tmp_path, monkeypatch,
):
    from core import config

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, frame = _wait_account(tmp_path, side="SHORT")
    frame.loc[frame.index[-2], "ma5"] = 101.5

    result = asyncio.run(validate_account_entry(
        account,
        "CAP/USDT",
        "SHORT",
        {
            "entry_mode": "CHANNEL_SWING",
            "entry_authority": "WAIT",
            "source": "WAIT_1M",
            "wait_trigger": candidate,
            "wait_trigger_id": candidate["trigger_id"],
            "wait_client_order_id": "WAIT" + candidate["trigger_id"][:32],
            "entry_authority_claim_id": candidate["trigger_id"],
            "entry_client_order_id": "WAIT" + candidate["trigger_id"][:32],
            "position_uuid": account.wait_entry_authority.position_uuid_for_trigger(
                candidate["trigger_id"],
            ),
        },
    ))

    assert result["type"] == "WAIT_LIVE_BIG_TRIGGER"
    assert result["side"] == "SHORT"


def test_wait_firewall_allows_short_continuation_despite_1m_kc_midline_rising(
    tmp_path, monkeypatch,
):
    from core import config

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, frame = _wait_account(tmp_path, side="SHORT")
    frame.loc[frame.index[-2], "kc_middle"] = (
        frame.loc[frame.index[-3], "kc_middle"] + 0.1
    )
    result = _validate_wait_candidate(account, candidate, "SHORT")
    assert result["type"] == "WAIT_LIVE_BIG_TRIGGER"


@pytest.mark.parametrize("timeframe", ["5m", "15m"])
def test_wait_firewall_does_not_add_5m_or_15m_strategy_filters(
    tmp_path, monkeypatch, timeframe,
):
    from core import config

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, frame = _wait_account(tmp_path, side="SHORT")
    if timeframe == "5m":
        frame.attrs["df_5m"].loc[1, "kc_middle"] = (
            frame.attrs["df_5m"].loc[0, "kc_middle"] + 0.1
        )
    else:
        frame.attrs["df_15m"].loc[1, "kc_middle"] = (
            frame.attrs["df_15m"].loc[0, "kc_middle"] + 0.1
        )
    result = _validate_wait_candidate(account, candidate, "SHORT")
    assert result["type"] == "WAIT_LIVE_BIG_TRIGGER"


def test_wait_firewall_does_not_apply_strategy_structure_gate(tmp_path, monkeypatch):
    from core import config
    from core.gates.macro_candle_structure_gate import MacroCandleStructureGate

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, _ = _wait_account(tmp_path)
    calls = []

    def veto(*args, **kwargs):
        calls.append((args, kwargs))
        return False, "TEST_MACRO_VETO"

    monkeypatch.setattr(MacroCandleStructureGate, "can_open", veto)

    result = _validate_wait_candidate(account, candidate, "LONG")
    assert result["type"] == "WAIT_LIVE_BIG_TRIGGER"
    assert calls == []


def test_final_wait_firewall_rejects_stale_live_quote(tmp_path, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "ENTRY_DISABLED_SYMBOLS", ())
    account, candidate, _ = _wait_account(tmp_path)
    account.wait_quote_provider = lambda _symbol: {
        "price": 100.9,
        "observed_at": time.monotonic(),
    }

    try:
        asyncio.run(validate_account_entry(
            account,
            "CAP/USDT",
            "LONG",
            {
                "entry_mode": "CHANNEL_SWING",
                "entry_authority": "WAIT",
                "source": "WAIT_1M",
                "wait_trigger": candidate,
                "wait_trigger_id": candidate["trigger_id"],
                "wait_client_order_id": "WAIT" + candidate["trigger_id"][:32],
                "entry_authority_claim_id": candidate["trigger_id"],
                "entry_client_order_id": "WAIT" + candidate["trigger_id"][:32],
                "position_uuid": account.wait_entry_authority.position_uuid_for_trigger(
                    candidate["trigger_id"],
                ),
            },
        ))
    except ValueError as exc:
        assert "WAIT_TRIGGER_STALE_OR_INVALID" in str(exc)
    else:
        raise AssertionError("A quote below the live trigger must be rejected")
