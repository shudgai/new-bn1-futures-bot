import pandas as pd
import pytest

from core.services.lobster_kc_exit_monitor import (
    EXIT_REASONS,
    LOBSTER_EXIT_STATE_KEY,
    LOBSTER_LIVE_EXIT_STATE_KEY,
    evaluate_lobster_intrabar_exit,
    evaluate_lobster_kc_exit,
)


_BASE_MS = 1_800_000_000_000


def _frame(last_closed_index, *, final_open=100.0, final_close=100.0,
           live_price=100.0, middle=100.0, snapshot_ms=None):
    rows = []
    for index in range(last_closed_index + 1):
        opened = final_open if index == last_closed_index else 100.0
        closed = final_close if index == last_closed_index else 100.0
        rows.append({
            "timestamp": _BASE_MS + index * 60_000,
            "open": opened,
            "high": max(opened, closed) + 1.0,
            "low": min(opened, closed) - 1.0,
            "close": closed,
            "kc_middle": middle,
            "is_closed": True,
        })
    live_open_ms = _BASE_MS + (last_closed_index + 1) * 60_000
    rows.append({
        "timestamp": live_open_ms,
        "open": 100.0,
        "high": max(100.0, live_price) + 0.1,
        "low": min(100.0, live_price) - 0.1,
        "close": live_price,
        "kc_middle": middle,
        "is_closed": False,
    })
    frame = pd.DataFrame(rows)
    frame.attrs.update(
        timeframe_ms=60_000,
        snapshot_ms=snapshot_ms if snapshot_ms is not None else live_open_ms + 10_000,
    )
    return frame


def _position(side, *, entry_timestamp_ms=None, extra=None):
    return {
        "side": side,
        "entry_price": 100.0,
        "open_timestamp_ms": (
            entry_timestamp_ms
            if entry_timestamp_ms is not None
            else _BASE_MS
        ),
        "extra": extra if extra is not None else {},
    }


def _trend_frame(interval_ms, middle_previous, middle_current):
    base = _BASE_MS
    rows = [
        {
            "timestamp": base,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "kc_middle": middle_previous,
            "is_closed": True,
        },
        {
            "timestamp": base + interval_ms,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "kc_middle": middle_current,
            "is_closed": True,
        },
    ]
    frame = pd.DataFrame(rows)
    frame.attrs.update(timeframe_ms=interval_ms)
    return frame


@pytest.mark.parametrize(
    ("side", "opened", "closed"),
    [("LONG", 100.0, 97.0), ("SHORT", 100.0, 103.0)],
)
def test_closed_opposite_long_body_exits_immediately(side, opened, closed, monkeypatch):
    frame = _frame(15, final_open=opened, final_close=closed)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: frame.attrs["snapshot_ms"] / 1000,
    )
    position = _position(side, entry_timestamp_ms=_BASE_MS + 14 * 60_000)

    evidence = evaluate_lobster_kc_exit(
        frame, side, position, now_ms=frame.attrs["snapshot_ms"],
    )

    assert evidence is not None
    assert evidence["reason"] == EXIT_REASONS["LONG_BODY"]
    assert evidence["body_atr"] >= 1.2
    assert position["extra"][LOBSTER_EXIT_STATE_KEY]["pending_reason"] == evidence["reason"]


@pytest.mark.parametrize(
    ("side", "opened", "closed", "previous_middle", "current_middle"),
    [
        ("SHORT", 100.0, 103.0, 101.0, 99.0),
        ("LONG", 100.0, 97.0, 99.0, 101.0),
    ],
)
def test_closed_opposite_body_does_not_exit_when_all_multi_timeframes_align(
    side, opened, closed, previous_middle, current_middle, monkeypatch,
):
    frame = _frame(15, final_open=opened, final_close=closed)
    frame.loc[frame.index[:-2], "kc_middle"] = previous_middle
    frame.loc[frame.index[-2], "kc_middle"] = current_middle
    frame.loc[frame.index[-1], "kc_middle"] = current_middle
    frame.attrs["df_3m"] = _trend_frame(
        180_000,
        previous_middle,
        current_middle,
    )
    frame.attrs["df_5m"] = _trend_frame(
        300_000,
        previous_middle,
        current_middle,
    )
    frame.attrs["df_15m"] = _trend_frame(
        900_000,
        previous_middle,
        current_middle,
    )
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: frame.attrs["snapshot_ms"] / 1000,
    )
    position = _position(side, entry_timestamp_ms=_BASE_MS + 14 * 60_000)

    evidence = evaluate_lobster_kc_exit(
        frame,
        side,
        position,
        frame_3m=frame.attrs["df_3m"],
        now_ms=frame.attrs["snapshot_ms"],
    )

    assert evidence is None


def test_pending_1_2_atr_exit_is_cleared_when_all_trends_align(monkeypatch):
    frame = _frame(15, final_open=100.0, final_close=103.0)
    frame.loc[frame.index[:-2], "kc_middle"] = 101.0
    frame.loc[frame.index[-2:], "kc_middle"] = 99.0
    frame.attrs["df_3m"] = _trend_frame(180_000, 101.0, 99.0)
    frame.attrs["df_5m"] = _trend_frame(300_000, 101.0, 99.0)
    frame.attrs["df_15m"] = _trend_frame(900_000, 101.0, 99.0)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: frame.attrs["snapshot_ms"] / 1000,
    )
    position = _position(
        "SHORT",
        entry_timestamp_ms=_BASE_MS + 14 * 60_000,
        extra={
            LOBSTER_EXIT_STATE_KEY: {
                "side": "SHORT",
                "position_id": str(_BASE_MS + 14 * 60_000),
                "pending_reason": EXIT_REASONS["LONG_BODY"],
                "active": True,
                "count": 0,
                "kind": "",
                "last_close_time_ms": 0,
            },
        },
    )

    evidence = evaluate_lobster_kc_exit(
        frame,
        "SHORT",
        position,
        frame_3m=frame.attrs["df_3m"],
        now_ms=frame.attrs["snapshot_ms"],
    )

    assert evidence is None
    assert position["extra"][LOBSTER_EXIT_STATE_KEY]["pending_reason"] == ""


def test_repeated_poll_does_not_increment_observation_and_two_medium_bars_exit(monkeypatch):
    position = _position("LONG", entry_timestamp_ms=_BASE_MS)
    first = _frame(15, final_open=100.0, final_close=98.7)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: first.attrs["snapshot_ms"] / 1000,
    )

    assert evaluate_lobster_kc_exit(
        first, "LONG", position, now_ms=first.attrs["snapshot_ms"],
    ) is None
    state = position["extra"][LOBSTER_EXIT_STATE_KEY]
    assert state["count"] == 1
    assert evaluate_lobster_kc_exit(
        first, "LONG", position, now_ms=first.attrs["snapshot_ms"],
    ) is None
    assert state["count"] == 1

    second = _frame(16, final_open=100.0, final_close=98.7)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: second.attrs["snapshot_ms"] / 1000,
    )
    evidence = evaluate_lobster_kc_exit(
        second, "LONG", position, now_ms=second.attrs["snapshot_ms"],
    )

    assert evidence is not None
    assert evidence["reason"] == EXIT_REASONS["MEDIUM_2BAR"]
    assert evidence["observation_count"] == 2


def test_three_layer_exit_uses_closed_1m_fast_body(monkeypatch):
    from core.services.exits.lobster_three_layer_exit import (
        evaluate_lobster_three_layer_exit,
    )

    frame = _frame(
        15,
        final_open=100.0,
        final_close=97.0,
        live_price=97.0,
        middle=98.5,
    )
    snapshot_ms = int(frame.attrs["snapshot_ms"])
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: snapshot_ms / 1000,
    )
    position = _position(
        "LONG",
        entry_timestamp_ms=_BASE_MS,
    )

    reason, ratio, details = evaluate_lobster_three_layer_exit(
        frame,
        position,
        99.5,
        now_ms=snapshot_ms,
    )

    assert reason == EXIT_REASONS["LONG_BODY"]
    assert ratio == 1.0
    assert details["lobster_closed_1m_evidence"]["reason"] == reason


def test_safe_side_close_releases_observation(monkeypatch):
    position = _position("LONG", entry_timestamp_ms=_BASE_MS)
    broken = _frame(15, final_open=100.0, final_close=98.7)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: broken.attrs["snapshot_ms"] / 1000,
    )
    evaluate_lobster_kc_exit(
        broken, "LONG", position, now_ms=broken.attrs["snapshot_ms"],
    )
    state = position["extra"][LOBSTER_EXIT_STATE_KEY]
    assert state["active"] is True

    recovered = _frame(16, final_open=99.0, final_close=100.1)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: recovered.attrs["snapshot_ms"] / 1000,
    )
    assert evaluate_lobster_kc_exit(
        recovered, "LONG", position, now_ms=recovered.attrs["snapshot_ms"],
    ) is None
    assert state["active"] is False
    assert state["count"] == 0


@pytest.mark.parametrize(
    ("side", "price"),
    [("LONG", 95.0), ("SHORT", 105.0)],
)
def test_intrabar_spike_uses_closed_atr_and_persists_pending_reason(
    side, price, monkeypatch,
):
    frame = _frame(15, live_price=price)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: frame.attrs["snapshot_ms"] / 1000,
    )
    position = _position(side, entry_timestamp_ms=_BASE_MS)

    evidence = evaluate_lobster_intrabar_exit(
        frame, side, position, price, now_ms=frame.attrs["snapshot_ms"],
    )

    assert evidence is not None
    assert evidence["reason"] == EXIT_REASONS["INTRABAR_SPIKE"]
    assert position["extra"][LOBSTER_LIVE_EXIT_STATE_KEY]["pending_reason"] == evidence["reason"]


@pytest.mark.parametrize(
    ("side", "price"),
    [("LONG", 95.0), ("SHORT", 105.0)],
)
def test_intrabar_exit_requires_and_accepts_persisted_authority(
    side, price, monkeypatch,
):
    import core.config
    from core.services.lobster_5m_policy import lobster_close_authority_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.delenv("LOBSTER_5M_POLICY_ENABLED", raising=False)
    frame = _frame(15, live_price=price)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: frame.attrs["snapshot_ms"] / 1000,
    )
    position = _position(side, entry_timestamp_ms=_BASE_MS)
    position["symbol"] = "龙虾/USDT"
    evidence = evaluate_lobster_intrabar_exit(
        frame, side, position, price, now_ms=frame.attrs["snapshot_ms"],
    )
    assert evidence is not None
    assert lobster_close_authority_problem(
        "龙虾/USDT", side, evidence["reason"], frame,
        position=position, current_price=price,
    ) is None


def test_peak_retrace_starts_from_entry_initialized_extreme(monkeypatch):
    frame = _frame(15, live_price=100.5)
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: frame.attrs["snapshot_ms"] / 1000,
    )
    position = _position(
        "LONG",
        extra={"highest_price": 105.0, "lowest_price": 100.0},
    )

    evidence = evaluate_lobster_intrabar_exit(
        frame, "LONG", position, 100.5, now_ms=frame.attrs["snapshot_ms"],
    )

    assert evidence is not None
    assert evidence["reason"] == EXIT_REASONS["PEAK_RETRACE"]
    assert evidence["highest_price"] == 105.0
    assert evidence["body_atr"] > 2.2


def test_stale_quote_does_not_advance_closed_bar_observation(monkeypatch):
    position = _position("LONG", entry_timestamp_ms=_BASE_MS)
    frame = _frame(
        15,
        final_open=100.0,
        final_close=98.7,
        snapshot_ms=_BASE_MS + 16 * 60_000 - 5_000,
    )
    monkeypatch.setattr(
        "core.services.lobster_kc_exit_monitor.time.time",
        lambda: (_BASE_MS + 16 * 60_000) / 1000,
    )

    assert evaluate_lobster_kc_exit(
        frame, "LONG", position, now_ms=frame.attrs["snapshot_ms"],
    ) is None
    assert LOBSTER_EXIT_STATE_KEY not in position["extra"]
